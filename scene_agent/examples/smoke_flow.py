"""Scene Agent end-to-end smoke flow (standard library only).

Runs the full write path against a live service and writes one JSON evidence
file: import -> load -> query/get -> plan -> commit -> verify -> versions ->
rollback -> undo -> checkpoint save/open -> final verify.

Usage (two terminals, from dji_ue5_3dgs):

    python -m scene_agent.server --root ./scene_agent_data --port 8770
    python scene_agent/examples/smoke_flow.py --base-url http://127.0.0.1:8770 --root ./scene_agent_data --out scene_agent/results

Exit code 0 only when every step and readback assertion passes.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEMO = HERE / "scene_import_demo.json"


def post(base, path, body, timeout=20):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip("/") + path, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"ok": False, "raw": raw}
    except Exception as exc:  # network / timeout
        return 0, {"ok": False, "transport_error": str(exc)}


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _expect(cond, what):
    if not cond:
        raise AssertionError("expected " + what)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Scene Agent end-to-end smoke flow")
    ap.add_argument("--base-url", default="http://127.0.0.1:8770")
    ap.add_argument("--root", default="", help="optional server data root, for file evidence")
    ap.add_argument("--out", default="scene_agent/results", help="evidence output directory")
    ap.add_argument("--keep-scene", action="store_true", help="reuse a fixed scene id (fails if exists)")
    args = ap.parse_args(argv)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix = "%s_%04x" % (stamp, random.randrange(0x10000))
    scene_id = "smoke_fixed" if args.keep_scene else "smoke_" + suffix
    run_id = "smoke_" + suffix
    evidence = {"schema": "gaia.scene_smoke/v1", "started_at": utcnow(),
                "base_url": args.base_url, "scene_id": scene_id, "steps": [],
                "verdicts": {}, "ok": False}
    failures = []

    def step(name, path, body, check=None):
        status, resp = post(args.base_url, path, body)
        item = {"name": name, "path": path, "http_status": status,
                "request": body, "response": resp}
        problem = None
        if status != 200:
            problem = "HTTP %s" % status
        elif not isinstance(resp, dict) or resp.get("ok") is not True:
            problem = "business error: %s" % json.dumps(resp.get("error"), ensure_ascii=False)
        elif check is not None:
            try:
                check(resp)
            except AssertionError as exc:
                problem = str(exc)
        item["pass"] = problem is None
        if problem:
            item["problem"] = problem
            failures.append("%s: %s" % (name, problem))
        evidence["steps"].append(item)
        print(("PASS " if item["pass"] else "FAIL ") + name + ("" if item["pass"] else "  | " + problem))
        return resp

    # 1. import v0000
    demo = json.loads(DEMO.read_text(encoding="utf-8"))
    demo.update({"scene_id": scene_id, "run_id": run_id, "command_id": run_id + "-c1"})
    imp = step("import_v0000", "/v1/scene/import", demo,
               lambda r: _expect(r["scene_version"] == 0 and r["manifest_sha256"], "v0 + manifest_sha256"))
    manifest_sha = imp.get("manifest_sha256")

    # 2. load + query + get
    load = step("load_v0", "/v1/scene/load", {"scene_id": scene_id},
                lambda r: _expect(r["scene_version"] == 0 and r["license_status"] == "declared", "v0 declared"))
    manifest_sha = load.get("manifest_sha256", manifest_sha)
    step("query_buildings", "/v1/scene/query",
         {"scene_id": scene_id, "filter": {"class": ["building"]}, "limit": 10},
         lambda r: _expect(r["n_total"] == 1, "one building"))
    step("get_bldg_003", "/v1/scene/get", {"scene_id": scene_id, "object_id": "bldg_003"},
         lambda r: _expect(r["element"]["transform"]["location_cm"] == [12000, -3400, 0], "location_cm"))

    # 3. plan + commit (move east 5 m)
    scene_ref = {"scene_id": scene_id, "scene_version": 0, "manifest_sha256": manifest_sha}
    plan = step("plan_move_east_5m", "/v1/scene/edit/plan",
                {"scene_ref": scene_ref, "utterance": "把3号楼往东移5米"},
                lambda r: _expect(r["requires_confirm"] is True and r["intent_id"], "intent + confirm"))
    intent_id = plan.get("intent_id")
    commit = step("commit_v1", "/v1/scene/edit/commit",
                  {"scene_ref": plan.get("intent", {}).get("scene_ref", scene_ref),
                   "intent_id": intent_id, "expected_version": 0, "confirm": True,
                   "run_id": run_id, "command_id": run_id + "-c2"},
                  lambda r: _expect(r["new_version"] == 1 and r["readback"] == "pass", "v1 readback"))
    if commit.get("scene_json_sha256"):
        evidence["verdicts"]["v1_scene_sha256"] = commit["scene_json_sha256"]

    # 4. verify v1 + version chain
    step("verify_v1", "/v1/scene/verify", {"scene_id": scene_id, "scene_version": 1},
         lambda r: _expect(r["readback"] == "pass" and all(c["pass"] for c in r["checks"]), "L1-L4"))
    step("versions_v1", "/v1/scene/versions", {"scene_id": scene_id},
         lambda r: _expect(r["chain_integrity"] == "ok" and r["current_version"] == 1, "chain ok"))
    step("get_bldg_003_after", "/v1/scene/get", {"scene_id": scene_id, "object_id": "bldg_003"},
         lambda r: _expect(r["element"]["transform"]["location_cm"] == [12500, -3400, 0], "moved +500 cm"))

    # 5. rollback to v0 (creates v2) and undo it (creates v3)
    rb = step("rollback_to_v0", "/v1/scene/rollback",
              {"scene_id": scene_id, "expected_version": 1, "to_version": 0,
               "confirm": True, "run_id": run_id, "command_id": run_id + "-c3"},
              lambda r: _expect(r["new_version"] == 2 and r["sha256_equals_target"] is True, "v2 == v0 bytes"))
    und = step("undo_rollback", "/v1/scene/undo",
               {"scene_id": scene_id, "expected_version": 2, "of_version": 2,
                "confirm": True, "run_id": run_id, "command_id": run_id + "-c4"},
               lambda r: _expect(r["new_version"] == 3 and r["sha256_equals_target"] is True, "v3 == v1 bytes"))
    step("verify_v3", "/v1/scene/verify", {"scene_id": scene_id, "scene_version": 3},
         lambda r: _expect(r["readback"] == "pass", "L1-L4"))

    # 6. checkpoint save + open (creates v4)
    cp = step("checkpoint_save", "/v1/scene/checkpoint/save",
              {"scene_id": scene_id, "version": 3, "label": "smoke", "run_id": run_id})
    cp_id = cp.get("checkpoint_id")
    step("checkpoint_open", "/v1/scene/checkpoint/open",
         {"scene_id": scene_id, "expected_version": 3, "checkpoint_id": cp_id,
          "confirm": True, "run_id": run_id, "command_id": run_id + "-c5"},
         lambda r: _expect(r["new_version"] == 4 and r["sha256_equals_checkpoint"] is True, "v4 == checkpoint"))
    step("verify_v4", "/v1/scene/verify", {"scene_id": scene_id, "scene_version": 4},
         lambda r: _expect(r["readback"] == "pass", "L1-L4"))

    # 7. optional file-level evidence
    if args.root:
        root = Path(args.root)
        files = []
        for path in sorted((root / "scenes" / scene_id).rglob("*")):
            if path.is_file():
                files.append({"path": str(path.relative_to(root)).replace("\\", "/"),
                              "bytes": path.stat().st_size})
        evidence["files"] = files

    evidence["verdicts"].update({"rollback_sha_equals": rb.get("sha256_equals_target"),
                                 "undo_sha_equals": und.get("sha256_equals_target")})
    evidence["finished_at"] = utcnow()
    evidence["ok"] = not failures
    evidence["failures"] = failures

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / ("scene_smoke_%s.json" % suffix)
    out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\nscene_id=%s  versions=0..4  ok=%s" % (scene_id, evidence["ok"]))
    print("evidence: %s" % out_path)
    if failures:
        for f in failures:
            print("  - " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
