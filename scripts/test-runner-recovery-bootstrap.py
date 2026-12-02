#!/usr/bin/env python3
"""Exercise the human-only runner recovery grant with a stateful fake gcloud."""
import json
import os
from pathlib import Path
import pty
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(os.environ.get("IYI_TEST_BOOTSTRAP_SCRIPT", ROOT / "bootstrap/bootstrap.sh"))
ROLE = "projects/iyi-lang/roles/iyiTryRunnerRecoveryDelete"
MEMBER = "serviceAccount:iyi-deployer@iyi-lang.iam.gserviceaccount.com"
MARKER = "managed-by: iyilang/infra bootstrap"
EXPRESSION = "resource.name == 'projects/iyi-lang/instances/iyi-newsletter' && resource.service == 'sqladmin.googleapis.com'"


def initial():
    bindings = [{"role": f"projects/iyi-lang/roles/{role}", "members": [MEMBER]} for role in
                ("iyiTerraformApply", "iyiRunSetIamPolicy")]
    bindings += [{"role": "roles/firebasehosting.admin", "members": [MEMBER]},
                 {"role": "projects/iyi-lang/roles/iyiNewsletterSqlInstance", "members": [MEMBER],
                  "condition": {"expression": EXPRESSION}}]
    return {"project": {"bindings": bindings}, "runner": {"metadata": {"name": "iyi-try-runner"},
            "status": {"url": None, "latestReadyRevisionName": None, "traffic": None,
                       "conditions": [{"type": "Ready", "status": "False"}]}},
            "runner_policy": {"bindings": []}, "role": None}


def fake(words):
    path = Path(os.environ["IYI_FAKE_STATE"])
    state = json.loads(path.read_text())
    with Path(os.environ["IYI_FAKE_CALLS"]).open("a") as out:
        out.write(json.dumps(words) + "\n")
    flags = dict(word[2:].split("=", 1) for word in words if word.startswith("--") and "=" in word)
    result = {}
    if words[:2] == ["config", "list"]:
        result = {}
    elif words[:2] == ["auth", "list"]:
        print("operator@example.test"); return
    elif words[:2] == ["auth", "print-access-token"]:
        print("local-fake-token"); return
    elif words[:2] == ["projects", "describe"]:
        print("477913052471"); return
    elif words[:2] == ["services", "list"]:
        return
    elif words[:3] == ["projects", "get-iam-policy", "iyi-lang"]:
        result = state["project"]
    elif words[:4] == ["run", "services", "describe", "iyi-try-runner"]:
        if state["runner"] is None:
            print("ERROR: Cannot find service [iyi-try-runner]", file=sys.stderr); raise SystemExit(1)
        result = state["runner"]
    elif words[:4] == ["run", "services", "get-iam-policy", "iyi-try-runner"]:
        result = state["runner_policy"]
    elif words[:3] == ["iam", "roles", "describe"] and words[3] == "iyiTryRunnerRecoveryDelete":
        if state["role"] is None:
            print("ERROR: NOT_FOUND: custom role not found", file=sys.stderr); raise SystemExit(1)
        result = state["role"]
    elif words[:3] == ["iam", "roles", "create"] and words[3] == "iyiTryRunnerRecoveryDelete":
        state["role"] = {"description": flags["description"], "stage": flags["stage"],
                         "includedPermissions": flags["permissions"].split(",")}
    elif words[:3] == ["iam", "roles", "update"] and words[3] == "iyiTryRunnerRecoveryDelete":
        state["role"]["stage"] = flags["stage"]
    elif words[:4] == ["run", "services", "add-iam-policy-binding", "iyi-try-runner"]:
        if flags.get("role") != ROLE or flags.get("member") != MEMBER or flags.get("condition") != "None":
            raise SystemExit("unsafe recovery grant")
        state["runner_policy"]["bindings"].append({"role": ROLE, "members": [MEMBER]})
    elif words[:4] == ["run", "services", "remove-iam-policy-binding", "iyi-try-runner"]:
        if flags.get("role") != ROLE or flags.get("member") != MEMBER or flags.get("condition") != "None":
            raise SystemExit("unsafe recovery revoke")
        state["runner_policy"]["bindings"] = [b for b in state["runner_policy"]["bindings"] if b.get("role") != ROLE]
    else:
        raise SystemExit(f"unexpected gcloud call: {words!r}")
    path.write_text(json.dumps(state))
    print(json.dumps(result))


def run(directory, state, *args):
    state_path = directory / "state.json"
    calls_path = directory / "calls.jsonl"
    state_path.write_text(json.dumps(state))
    calls_path.write_text("")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GOOGLE_", "CLOUDSDK_")) and key not in ("CI", "GITHUB_ACTIONS", "IYI_BILLING_ACCOUNT")}
    env.update(PATH=f"{directory}:/usr/bin:/bin", IYI_FAKE_STATE=str(state_path), IYI_FAKE_CALLS=str(calls_path))
    argv = ["/bin/bash", str(SCRIPT), *args]
    if "--apply" in args:
        primary, secondary = pty.openpty()
        proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=secondary, stdout=secondary, stderr=secondary, close_fds=True)
        os.close(secondary)
        chunks = []
        while True:
            try: data = os.read(primary, 4096)
            except OSError: break
            if not data: break
            chunks.append(data)
        os.close(primary)
        code, text = proc.wait(), b"".join(chunks).decode(errors="replace")
    else:
        result = subprocess.run(argv, cwd=ROOT, env=env, text=True, capture_output=True)
        code, text = result.returncode, result.stdout + result.stderr
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
    return code, text, json.loads(state_path.read_text()), calls


def mutations(calls):
    return [call for call in calls if any(x in call for x in ("create", "update", "add-iam-policy-binding", "remove-iam-policy-binding"))]


def main():
    with tempfile.TemporaryDirectory(prefix="iyi-recovery-bootstrap-") as temp:
        directory = Path(temp)
        executable = directory / "gcloud"
        executable.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(__file__)} --fake-gcloud \"$@\"\n")
        executable.chmod(0o755)
        code, text, state, calls = run(directory, initial(), "--dry-run", "--grant-runner-recovery-delete")
        assert code == 0 and not calls and "run.services.delete" in text and "--condition=None" in text, (code, text, calls)
        assert "projects add-iam-policy-binding" not in text, "dry run must not grant delete at project scope"
        code, text, state, calls = run(directory, initial(), "--apply", "--grant-runner-recovery-delete")
        assert code == 0 and state["role"]["includedPermissions"] == ["run.services.delete"] and state["runner_policy"]["bindings"] == [{"role": ROLE, "members": [MEMBER]}], (code, text, state)
        code, text, again, calls = run(directory, state, "--apply", "--grant-runner-recovery-delete")
        assert code == 0 and not mutations(calls) and again == state, (code, text, calls)
        code, text, _, calls = run(directory, state, "--check", "--grant-runner-recovery-delete")
        assert code == 0 and "READY" in text and not mutations(calls), (code, text, calls)
        disabled = json.loads(json.dumps(state))
        disabled["role"]["stage"] = "DISABLED"
        code, text, enabled, calls = run(directory, disabled, "--apply", "--grant-runner-recovery-delete")
        assert code != 0 and "disabled" in text.lower() and not mutations(calls) and enabled == disabled, (
            "grant must not reactivate a disabled role", code, text, calls)
        code, text, disabled_removed, calls = run(directory, disabled, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and disabled_removed["runner_policy"]["bindings"] == [] and disabled_removed["role"]["stage"] == "DISABLED", (
            "revoke must remain available for a disabled role", code, text, calls)
        code, text, removed, calls = run(directory, state, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and removed["runner_policy"]["bindings"] == [] and len(mutations(calls)) == 1, (code, text, calls)
        code, text, _, calls = run(directory, removed, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and not mutations(calls), "revoking an absent grant must be a no-op"
        replaced = json.loads(json.dumps(removed))
        replaced["runner_policy"] = {"bindings": [{"role": "roles/run.invoker",
            "members": ["serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"]}]}
        code, text, after_replace, calls = run(directory, replaced, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and not mutations(calls) and after_replace == replaced, (
            "revoke after replacement must leave the new invoker grant untouched", text, calls)
        mixed = json.loads(json.dumps(state))
        mixed["runner_policy"]["bindings"].append({"role": "roles/run.invoker",
            "members": ["serviceAccount:iyi-try@iyi-lang.iam.gserviceaccount.com"]})
        code, text, removed_mixed, calls = run(directory, mixed, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and removed_mixed["runner_policy"]["bindings"] == [mixed["runner_policy"]["bindings"][1]], (
            "revoke must preserve unrelated invoker bindings", text, calls)
        for label, extra in (
            ("unconditioned-project-recovery", {"role": ROLE, "members": [MEMBER]}),
            ("conditioned-project-recovery", {"role": ROLE, "members": [MEMBER], "condition": {"expression": "true"}}),
            ("wider-project-role", {"role": "roles/run.admin", "members": [MEMBER]}),
        ):
            unsafe = initial()
            unsafe["project"]["bindings"].append(extra)
            code, text, _, calls = run(directory, unsafe, "--apply", "--grant-runner-recovery-delete")
            assert code != 0 and not mutations(calls), (label, text, calls)
        for bad_policy in (
            {"bindings": [{"role": ROLE, "members": [MEMBER], "condition": {"expression": "true"}}]},
            {"bindings": [{"role": ROLE, "members": [MEMBER, "allUsers"]}]},
            {"bindings": [{"role": "roles/run.admin", "members": [MEMBER]}]},
        ):
            unsafe = initial(); unsafe["runner_policy"] = bad_policy
            code, text, _, calls = run(directory, unsafe, "--apply", "--grant-runner-recovery-delete")
            assert code != 0 and not mutations(calls), (bad_policy, text, calls)
        unsafe = initial(); unsafe["role"] = {"description": MARKER, "stage": "GA", "includedPermissions": ["run.services.delete", "run.services.update"]}
        code, text, _, calls = run(directory, unsafe, "--apply", "--grant-runner-recovery-delete")
        assert code != 0 and not mutations(calls), ("extra role permission accepted", text, calls)
        unsafe = initial(); unsafe["role"] = {"description": "unowned", "stage": "GA", "includedPermissions": ["run.services.delete"]}
        code, text, _, calls = run(directory, unsafe, "--apply", "--grant-runner-recovery-delete")
        assert code != 0 and not mutations(calls), ("unowned role accepted", text, calls)
        unsafe = initial(); unsafe["runner"]["status"]["latestReadyRevisionName"] = "ready"
        code, text, _, calls = run(directory, unsafe, "--apply", "--grant-runner-recovery-delete")
        assert code != 0 and not mutations(calls), (text, calls)
        gone = initial(); gone["runner"] = None
        code, text, _, calls = run(directory, gone, "--apply", "--revoke-runner-recovery-delete")
        assert code == 0 and not mutations(calls), "revoking after service removal must be a no-op"
        code, text, _, calls = run(directory, initial(), "--dry-run", "--grant-runner-recovery-delete", "--revoke-runner-recovery-delete")
        assert code == 2 and not calls, "grant and revoke flags are mutually exclusive"
    print("Recovery bootstrap grants only the exact runner and revokes idempotently.")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake-gcloud":
        fake(sys.argv[2:])
    else:
        main()
