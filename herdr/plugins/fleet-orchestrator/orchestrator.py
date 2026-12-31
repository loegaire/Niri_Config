#!/usr/bin/env python3
"""Native Herdr plugin for 6-worker OMP fleet management across Local + delldeb."""

import fcntl
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("HUNT_ROOT", "/home/thinh/private-bug-bounty")).resolve()
STATE_DIR = ROOT / ".hunt-runner"
CLAIMS_DIR = STATE_DIR / "claims"
PROMPTS_DIR = STATE_DIR / "prompts"
SESSIONS_DIR = STATE_DIR / "sessions"
AGENTS_DIR = STATE_DIR / "agents"
HERDR_STATE_FILE = STATE_DIR / "herdr-fleet.json"
LOCK_FILE = STATE_DIR / "herdr-fleet.lock"

REMOTE_HOST = "delldeb"
REMOTE_ROOT = str(ROOT)
LENOVO_SSH_HOST = "lenovo-debian"
LENOVO_ROOT = "/home/trang/private-bug-bounty"
LENOVO_HERDR = "lenovo"
REMOTE_HOSTS = ["delldeb", LENOVO_SSH_HOST]
REMOTE_ROOTS = {"delldeb": str(ROOT), LENOVO_SSH_HOST: LENOVO_ROOT}


def remote_info(slot: int) -> dict:
    """Per-worker host/root/backend. Slots 3-5 stay on delldeb/omp; slot 6 is the
    new pi worker on lenovo-debian (herdr machine label `lenovo`)."""
    if slot == 6:
        return {"ssh_host": LENOVO_SSH_HOST, "root": LENOVO_ROOT,
                "herdr_machine": LENOVO_HERDR, "backend": "pi"}
    return {"ssh_host": "delldeb", "root": str(ROOT),
            "herdr_machine": "delldeb", "backend": "omp"}


def is_pi_slot(slot: int) -> bool:
    return slot == 6


def agent_name(slot: int) -> str:
    """Herdr agent/workspace name: ompN for omp slots, `pi` for the lenovo pi slot."""
    return "pi" if is_pi_slot(slot) else f"omp{slot}"



DEFAULT_MODEL = os.environ.get("HUNT_MODEL", "moonshotai/kimi-k3.1-pro")
HERDR_BIN = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "/home/thinh/.local/bin/herdr"

SSH_OPTS = [
    "-o", "BatchMode=yes",
    "-o", "ConnectTimeout=10",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=6",
]




HC_BIN = os.environ.get("HC_BIN_PATH") or shutil.which("hc") or "/home/thinh/.local/bin/hc"


def hc_cmd(*args: str, timeout: int = 45) -> dict:
    try:
        proc = subprocess.run([HC_BIN, *args], capture_output=True, text=True, timeout=timeout)
    except Exception:
        return {}
    out = (proc.stdout or "").strip()
    if not out:
        return {}
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                pass
    return {"_text": out}


def hc_terminals() -> dict[str, dict]:
    res = hc_cmd("ls")
    tss = (res or {}).get("terminals") or []
    return {t.get("name") or t.get("address"): t for t in tss if t.get("name")}


def hc_read(name: str) -> str:
    try:
        pr = subprocess.run([HC_BIN, "read", name], capture_output=True, text=True, timeout=10)
        return pr.stdout or ""
    except Exception:
        return ""


def hc_send(name: str, text: str) -> dict:
    return hc_cmd("send", name, text)


def hc_keys(name: str, *keys: str) -> dict:
    flat: list[str] = []
    for k in keys:
        if isinstance(k, (list, tuple)):
            flat.extend(str(x) for x in k)
        else:
            flat.append(str(k))
    return hc_cmd("keys", name, *flat)


def hc_kill(name: str) -> dict:
    return hc_cmd("kill", name)


def hc_slot_agent(slot: int) -> dict | None:
    name = f"omp{slot}"
    t = hc_terminals().get(name)
    if not t:
        return None
    status = t.get("status")
    if not status:
        status = "working" if t.get("state") == "live" else "idle"
    return {"name": name, "pane_id": name, "workspace_id": None,
            "agent_status": status, "backend": "hc"}


def hc_local_agents(state: dict) -> dict[str, dict]:
    hc_slots = set(state.get("hc_slots") or [])
    out: dict[str, dict] = {}
    for slot in range(3):
        if slot in hc_slots:
            ag = hc_slot_agent(slot)
            if ag:
                out[f"omp{slot}"] = ag
    return out


def combined_local_agents(state: dict) -> dict[str, dict]:
    """herdr local agents, except slots managed by hc, which come from hc."""
    herdr = list_agents(False) or {}
    hc_slots = set(state.get("hc_slots") or [])
    out: dict[str, dict] = {}
    for name, ag in herdr.items():
        m = re.match(r"^omp([0-6])$", name or "")
        if m and int(m.group(1)) in hc_slots:
            continue
        out[name] = ag
    for name, ag in hc_local_agents(state).items():
        out[name] = ag
    return out


def combined_remote_agents() -> dict[str, dict] | None:
    """Merge omp3-5 (delldeb) and omp6 (lenovo-pi) into one agent map."""
    out: dict[str, dict] = {}
    ok = False
    for slot in (3, 4, 5, 6):
        ags = list_agents(slot)
        if ags is None:
            continue
        ok = True
        out.update(ags)
    return out if ok else None


def is_hc_slot(slot: int, state: dict) -> bool:
    return slot in (state.get("hc_slots") or [])


def herdr_pane_read_text(slot: int, pane_id: str) -> str:
    """Read a pane as text on either backend. Remote herdr returns plain text,
    not the JSON envelope herdr_cmd parses; without this the blocked re-kick
    path sees an empty _text and never fires for omp3-6."""
    cmd = [HERDR_BIN]
    if is_remote(slot):
        cmd.extend(["--machine", remote_info(slot)["herdr_machine"]])
    cmd.extend(["pane", "read", pane_id, "--format", "text"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return proc.stdout or ""
    except Exception:
        return ""


def op(slot: int, hc: bool, *args: str, timeout: int = 45) -> dict:
    """Backend-aware replacement for herdr_cmd(slot, ...)."""
    if not hc:
        if args and args[0] == "pane" and len(args) >= 2 and args[1] == "read":
            return {"_text": herdr_pane_read_text(slot, args[2])}
        return herdr_cmd(slot, *args, timeout=timeout)
    name = f"omp{slot}"
    if not args:
        return {}
    head = args[0]
    if head == "workspace" and len(args) >= 2 and args[1] == "close":
        return hc_kill(name)
    if head == "agent" and len(args) >= 2 and args[1] == "prompt":
        return hc_send(name, args[3]) if len(args) >= 4 else {}
    if head == "agent" and len(args) >= 2 and args[1] == "send-keys":
        return hc_keys(name, args[3]) if len(args) >= 4 else {}
    if head == "pane" and len(args) >= 2 and args[1] == "read":
        return {"_text": hc_read(name)}
    if head == "pane" and len(args) >= 2 and args[1] == "send-keys":
        return hc_keys(name, *args[3:]) if len(args) >= 4 else {}
    if head == "pane" and len(args) >= 2 and args[1] == "send-text":
        return hc_send(name, args[3]) if len(args) >= 4 else {}
    if head == "workspace" and len(args) >= 2 and args[1] == "create":
        raise RuntimeError("hc workspace create is handled by hc_launch")
    return herdr_cmd(slot, *args, timeout=timeout)


def hc_launch(slot: int, target: str, state: dict) -> dict:
    old = f"omp{slot}"
    if old in hc_terminals():
        hc_kill(old)
        for _ in range(40):
            if old not in hc_terminals():
                break
            time.sleep(0.25)
    model = state.get("model") or DEFAULT_MODEL
    prov = provider_for(slot)
    mspec = model_spec_for(slot, model)
    cwd = str(ROOT / target)
    sdir_path = SESSIONS_DIR / f"omp{slot}" / target
    sdir_path.mkdir(parents=True, exist_ok=True)
    session_dir = str(sdir_path)
    config_path = str(Path.home() / ".omp" / "agent" / "profiles" / f"{prov}.yml")
    prompt_file = write_worker_prompt(slot, target)
    omp_args = [
        "--config", config_path,
        "--model", mspec,
        "--cwd", cwd,
        "--session-dir", session_dir,
        "--motion", "none",
        "--auto-approve",
    ]
    resume_file = find_resumable_jsonl(slot, target)
    if resume_file:
        omp_args.extend(["--resume", resume_file])
    env_args = [
        "env",
        "JAVA_HOME=/home/thinh/.local/jdk21",
        "SECLISTS_DIR=/home/thinh/SecLists",
        "GOG_KEYRING_BACKEND=file",
        "GOG_KEYRING_PASSWORD=1"
    ]
    res = hc_cmd("run", "--bg", "--name", old, *env_args, "omp", *omp_args, timeout=60)
    if not res or "error" in str(res):
        raise RuntimeError(f"hc launch failed for omp{slot} on {target}: {res}")
    loop_cmd = loop_command(prompt_file)
    sent = False
    for _ in range(80):
        if old not in hc_terminals():
            raise RuntimeError(f"omp{slot} terminal disappeared during launch")
        time.sleep(0.5)
        screen = hc_read(old)
        if "Kimi" in screen or "❯" in screen or "Loop" in screen:
            hc_send(old, loop_cmd)
            sent = True
            break
    if not sent:
        time.sleep(3)
        hc_send(old, loop_cmd)
    info = {
        "slot": slot,
        "remote": False,
        "target": target,
        "workspace_id": None,
        "pane_id": old,
        "started_at": time.time(),
        "prompt_file": prompt_file,
        "backend": "hc",
    }
    state.setdefault("workers", {})[str(slot)] = info
    state.setdefault("paused", {})[str(slot)] = False
    hc_slots = state.setdefault("hc_slots", [])
    if slot not in hc_slots:
        hc_slots.append(slot)
    return info


def ensure_dirs() -> None:
    for d in (STATE_DIR, CLAIMS_DIR, PROMPTS_DIR, SESSIONS_DIR, AGENTS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    ensure_dirs()
    if HERDR_STATE_FILE.is_file():
        try:
            return json.loads(HERDR_STATE_FILE.read_text())
        except Exception:
            pass
    return {"paused": {}, "workers": {}, "model": DEFAULT_MODEL}


def save_state(state: dict) -> None:
    ensure_dirs()
    tmp = HERDR_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(HERDR_STATE_FILE)


def provider_for(slot: int) -> str:
    return "nvidia-nim" if slot == 0 else f"nvidia-nim{slot}"


def model_spec_for(slot: int, model: str) -> str:
    prov = provider_for(slot)
    clean = re.sub(r"^nvidia-nim\d*/", "", model)
    return f"{prov}/{clean}"


def is_remote(slot: int) -> bool:
    return slot >= 3


def herdr_cmd(slot_or_remote, *args: str, timeout: int = 45) -> dict:
    if isinstance(slot_or_remote, bool):
        remote = slot_or_remote
        machine = REMOTE_HOST if remote else None
    else:
        slot = int(slot_or_remote)
        remote = is_remote(slot)
        machine = remote_info(slot)["herdr_machine"] if remote else None
    cmd = [HERDR_BIN]
    if machine:
        cmd.extend(["--machine", machine])
    cmd.extend(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    out = (proc.stdout or "").strip()
    if not out:
        return {}
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:
                pass
    return {}


def list_agents(remote: bool | int) -> dict[str, dict] | None:
    """Return {name: agent_dict}, or None if the Herdr query failed / timed out over SSH!"""
    try:
        res = herdr_cmd(remote, "agent", "list")
    except Exception:
        return None
    if not res or "error" in res or "result" not in res:
        return None
    agents = (res.get("result") or {}).get("agents") or []
    # lenovo/herdr can emit a degraded record without `name` (post readiness
    # timeout): fall back to the `agent` kind field so the pi slot stays visible.
    return {a.get("name") or a.get("agent"): a for a in agents if (a.get("name") or a.get("agent"))}


def list_workspaces(remote: bool | int) -> dict[str, dict] | None:
    """Return {workspace_id: ws_dict}, or None if the Herdr query failed / timed out."""
    try:
        res = herdr_cmd(remote, "workspace", "list")
    except Exception:
        return None
    if not res or "error" in res or "result" not in res:
        return None
    wss = (res.get("result") or {}).get("workspaces") or []
    return {w.get("workspace_id"): w for w in wss if w.get("workspace_id")}


def sorted_unfinished_targets() -> list[str]:
    numbered = []
    named = []
    for entry in os.listdir(ROOT):
        if entry.startswith(".") or entry.endswith(" (done)"):
            continue
        full = ROOT / entry
        if not full.is_dir() or not (full / "target.txt").is_file():
            continue
        # `.hold` = parked for a human decision (e.g. report written, awaiting redaction/submit call);
        # the fleet must not re-claim it until the operator removes the marker.
        if (full / ".hold").is_file():
            continue
        m = re.match(r"^(\d+)(?:-(.*))?$", entry)
        if m:
            numbered.append((int(m.group(1)), entry))
        else:
            named.append(entry)
    numbered.sort(key=lambda x: (x[0], x[1]))
    named.sort()
    return [name for _, name in numbered] + named


def target_class(name: str) -> str:
    """herdr fleet partition: 'github' when target.txt declares Platform: GitHub, else 'platform'."""
    try:
        head = (ROOT / name / "target.txt").read_text(errors="replace")[:2000]
    except OSError:
        head = ""
    return "github" if re.search(r"^Platform:\s*GitHub", head, re.I | re.M) else "platform"


def claim_next_target(slot: int, active_slots: set[int], state: dict | None = None) -> str | None:
    ensure_dirs()
    candidates = sorted_unfinished_targets()
    # herdr fleet partition: per-slot preferred target class from herdr-fleet.json
    # ("target_classes": {"<slot>": "platform"|"github", ...}); absent = no filter.
    # Slots prefer their own class but AUTOJUMP to the other class when it is the
    # only one with free (unclaimed) targets left, so nobody idles while work exists.
    want_class = ((state or {}).get("target_classes") or {}).get(str(slot))
    if want_class:
        other_class = "platform" if want_class == "github" else "github"
        candidates = (
            [t for t in candidates if target_class(t) == want_class]
            + [t for t in candidates if target_class(t) == other_class]
        )
    # Build set of targets assigned to ANY other slot in state["workers"] (even if paused or temporarily offline!)
    reserved_by_others = set()
    if state:
        for s_key, winfo in (state.get("workers") or {}).items():
            if s_key != str(slot) and isinstance(winfo, dict) and winfo.get("target"):
                reserved_by_others.add(winfo["target"])

    # Keep existing claim if this slot already holds a valid unfinished target not owned by another slot
    for cdir in CLAIMS_DIR.iterdir():
        if not cdir.is_dir():
            continue
        owner_f = cdir / "owner"
        if owner_f.is_file():
            parts = owner_f.read_text().strip().split()
            if parts and parts[0] == str(slot):
                tname = cdir.name
                if tname not in reserved_by_others and (ROOT / tname / "target.txt").is_file() and not (ROOT / f"{tname} (done)").exists():
                    return tname
                shutil.rmtree(cdir, ignore_errors=True)

    busy_targets = set(reserved_by_others)
    for cdir in CLAIMS_DIR.iterdir():
        if not cdir.is_dir():
            continue
        owner_f = cdir / "owner"
        if owner_f.is_file():
            parts = owner_f.read_text().strip().split()
            if parts and parts[0].isdigit():
                oslot = int(parts[0])
                # Never steal a claim belonging to a paused or state-tracked worker!
                state_has_slot = bool(state and (state.get("workers") or {}).get(str(oslot)))
                if oslot in active_slots or state_has_slot:
                    busy_targets.add(cdir.name)
                    continue
        shutil.rmtree(cdir, ignore_errors=True)

    for target in candidates:
        if target in busy_targets:
            continue
        cdir = CLAIMS_DIR / target
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "owner").write_text(f"{slot} HERDR {int(time.time())}\n")
        sdir = AGENTS_DIR / f"omp{slot}"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "target").write_text(f"{target}\n")
        return target
    return None


def release_claim(slot: int) -> None:
    if not CLAIMS_DIR.is_dir():
        return
    for cdir in CLAIMS_DIR.iterdir():
        if not cdir.is_dir():
            continue
        owner_f = cdir / "owner"
        if owner_f.is_file():
            parts = owner_f.read_text().strip().split()
            if parts and parts[0] == str(slot):
                shutil.rmtree(cdir, ignore_errors=True)
    tf = AGENTS_DIR / f"omp{slot}" / "target"
    if tf.is_file():
        tf.unlink(missing_ok=True)


def sync_to_remote(slot: int, target: str) -> None:
    info = remote_info(slot)
    src = f"{ROOT / target}/"
    dst = f"{info['ssh_host']}:{info['root']}/{target}/"
    subprocess.run(
        ["ssh", *SSH_OPTS, info["ssh_host"], f"mkdir -p '{info['root']}/{target}'"],
        check=True, timeout=20,
    )
    subprocess.run(
        [
            "rsync", "-az",
            "-e", "ssh " + " ".join(SSH_OPTS),
            "--exclude=node_modules", "--exclude=.git",
            "--exclude=*.apk", "--exclude=*.ipa",
            src, dst,
        ],
        check=True,
        timeout=120,
    )


def sync_from_remote(slot: int, target: str) -> None:
    (ROOT / target).mkdir(parents=True, exist_ok=True)
    info = remote_info(slot)
    src = f"{info['ssh_host']}:{info['root']}/{target}/"
    dst = f"{ROOT / target}/"
    subprocess.run(
        [
            "rsync", "-az",
            "-e", "ssh " + " ".join(SSH_OPTS),
            "--exclude=node_modules", "--exclude=.git",
            "--exclude=repos/", "--exclude=java-tron/",
            "--exclude=*.deb", "--exclude=*.apk", "--exclude=*.ipa",
            src, dst,
        ],
        check=False,
        timeout=180,
    )


def loop_command(prompt_file: str) -> str:
    return f"/loop --until 'test -f .exhausted' @{prompt_file}"


def write_worker_prompt(slot: int, target: str) -> str:
    if target_class(target) == "github":
        # Operator policy: GitHub PVR submissions are autonomous. Two logged adversarial
        # self-review rounds, then the agent files the report itself and marks done.
        submit_rule = (
            "This is a GitHub PVR target: submission is AUTONOMOUS, no operator confirmation. "
            "Once the report passes the ghsa-submission pre-submit gate AND two logged adversarial "
            "self-review rounds (round 1: hunt for low-impact, intended-behavior, documented, "
            "out-of-scope, or false-positive angles and record why each fails; round 2: rerun the "
            "one-command PoC on the pinned release and re-verify every raw request/response pair, "
            "version pin, dedup, Credits @loegaire and @aholicg and the VERBATIM CVE-request line: 'Please request a CVE ID if possible for this advisory when publishing, and credit @loegaire and @aholicg.'), submit it yourself "
            "via the PVR API, record the returned ghsa_id in notes.md, create `.solved`, then "
            "create `.exhausted` to mark the target done. Platform (bug bounty) targets remain "
            "stage-only until the operator signals."
        )
    else:
        submit_rule = (
            "Do NOT submit reports externally unless explicitly instructed by the operator in this "
            "pane; keep validated reports staged in `report.md` ready for immediate submission when signaled."
        )
    prompt_text = f"""You are autonomous assessment worker {agent_name(slot)} running inside Herdr.
Assigned workspace directory: {target}.
This prompt is managed by omp /loop. Continue from existing progress without repeating completed steps.

Workflow requirements:
1. Read target.txt, AGENTS.md, notes.md, and checklist.md first. Create notes.md and report.md in {target}/ immediately if missing.
2. Strictly obey the scope and rules in target.txt. Never interact with out-of-scope assets or perform disruptive actions.
2a. HARD GATES - never file test/probe/junk PVR reports on real repos (two incidents: dapr "probe-test", KernelSU "__pvr_probe__"); before EVERY submission run the scope check in AGENTS.md (Maintainer-scope sections + the repo row in github-findings.md) - if a prior report on this repo was closed or the finding matches a declined class, DO NOT FILE, log the kill reason.
2b. Every report ends with this CVE-request line VERBATIM (no paraphrase): "Please request a CVE ID if possible for this advisory when publishing, and credit @loegaire and @aholicg."
3. Environment capabilities:
   - Native `computer` (desktop UI automation) AND headless `browser` are enabled. {submit_rule}
   - Primary and alternate email accounts are available via `gog` and `gog_alt` MCP tools and CLI.
   - For mobile/Android tasks, call `samsung-call --label "{target}" "<mobile task>"` (see `samsung-mobile` skill); it spawns an on-demand Samsung workspace in Herdr, runs the task on the rooted phone, returns the result, and closes automatically when done.
   - Full CLI toolkit is in PATH (`~/go/bin`, `~/.bun/bin`, `~/.local/bin`, SecLists at `$HOME/SecLists`).
4. On every turn:
   - Apply relevant workflow skills from your skill list.
   - Record timestamped commands, observations, and next steps in `notes.md`.
   - Update completed items `[x]` in `checklist.md`.
   - Validate any candidate finding with `triage-validation` and maintain `report.md` using `report-writing` format before ending every turn.
   - There is no time limit. Keep working and turning until you genuinely judge all in-scope surfaces exhausted or externally blocked AND `notes.md` + `report.md` are complete, then create `.exhausted` in the target root to mark the target done. `/loop` stops and the fleet rotates you to the next target.
"""
    if is_pi_slot(slot):
        prompt_text = prompt_text.replace(
            "This prompt is managed by omp /loop. Continue from existing progress without repeating completed steps.",
            "This prompt is managed by the fleet orchestrator. Continue from existing progress without repeating completed steps; when this prompt is re-submitted after an idle or provider failure, resume the hunt where it stopped.",
        ).replace(
            "`/loop` stops and the fleet rotates you to the next target.",
            "When the target is done, the orchestrator rotates you to the next target; if pi goes idle or a provider turn fails, the orchestrator re-kickstarts you by re-submitting this prompt.",
        )
    local_p = PROMPTS_DIR / f"{agent_name(slot)}.md"
    local_p.write_text(prompt_text)
    if is_remote(slot):
        info = remote_info(slot)
        rem_p = f"{info['root']}/.hunt-runner/prompts/{agent_name(slot)}.md"
        subprocess.run(
            ["ssh", *SSH_OPTS, info["ssh_host"], f"mkdir -p {info['root']}/.hunt-runner/prompts && cat > {rem_p}"],
            input=prompt_text,
            text=True,
            check=True,
            timeout=30,
        )
        return rem_p
    return str(local_p)


def target_exhausted(slot: int, target: str) -> bool:
    tdir = ROOT / target
    done_dir = ROOT / f"{target} (done)"

    def local_exhausted() -> bool:
        if (tdir / ".exhausted").is_file():
            return True
        return done_dir.is_dir() and (not tdir.is_dir() or not any(tdir.iterdir()))

    if local_exhausted():
        return True
    if is_remote(slot):
        sync_from_remote(slot, target)
        return local_exhausted()
    return False


def mark_target_done(slot: int, target: str) -> bool:
    tdir = ROOT / target
    done_dir = ROOT / f"{target} (done)"
    info = remote_info(slot)
    if is_remote(slot) and tdir.is_dir():
        sync_from_remote(slot, target)
    if done_dir.exists():
        if tdir.is_dir():
            # Merge newer files from duplicate unfinished dir into existing ` (done)` dir without losing work
            subprocess.run(["rsync", "-au", f"{tdir}/", f"{done_dir}/"], check=False, timeout=60)
            shutil.rmtree(tdir, ignore_errors=True)
        if is_remote(slot):
            subprocess.run(
                [
                    "ssh", *SSH_OPTS, info["ssh_host"],
                    f'cd "{info["root"]}" && if [ -d "{target}" ] && [ -e "{target} (done)" ]; then rsync -au "{target}/" "{target} (done)/" && rm -rf "{target}"; elif [ -d "{target}" ]; then mv -- "{target}" "{target} (done)"; fi',
                ],
                check=False, timeout=60,
            )
        release_claim(slot)
        return True
    if not tdir.is_dir():
        return False
    subprocess.run(
        [
            "ssh", *SSH_OPTS, info["ssh_host"],
            f'cd "{info["root"]}" && if [ -d "{target}" ] && [ ! -e "{target} (done)" ]; then mv -- "{target}" "{target} (done)"; elif [ -d "{target}" ] && [ -e "{target} (done)" ]; then rsync -au "{target}/" "{target} (done)/" && rm -rf "{target}"; fi',
        ],
        check=False, timeout=60,
    )
    tdir.rename(done_dir)
    release_claim(slot)
    return True


def detect_bare_restored_slots(remote: bool) -> set[int]:
    """Find live omp sessions restored by Herdr without `--config .../profiles/nvidia-nim*.yml`."""
    bad: set[int] = set()
    script = r"""
import re, subprocess
out = subprocess.check_output(["ps", "-eo", "cmd"], text=True, stderr=subprocess.DEVNULL)
for ln in out.splitlines():
    if "/omp " not in ln or "--resume" not in ln:
        continue
    if "--config " in ln and "nvidia-nim" in ln:
        continue
    m = re.search(r"/\.hunt-runner/sessions/omp([0-5])/", ln)
    if m:
        print(m.group(1))
"""
    try:
        if remote:
            proc = subprocess.run(["ssh", *SSH_OPTS, REMOTE_HOST, "python3", "-"], input=script, text=True, capture_output=True, timeout=15)
        else:
            proc = subprocess.run(["python3", "-"], input=script, text=True, capture_output=True, timeout=10)
        for ln in (proc.stdout or "").splitlines():
            ln = ln.strip()
            if ln.isdigit():
                bad.add(int(ln))
    except Exception:
        pass
    return bad


def find_resumable_jsonl(slot: int, target: str) -> str:
    code = r"""
import glob, json, os, sys
sdir, tcwd = sys.argv[1], os.path.abspath(sys.argv[2])
best_p, best_m = "", -1.0
for p in glob.glob(os.path.join(sdir, "*.jsonl")):
    if os.path.basename(p) == "changes.jsonl":
        continue
    try:
        m = os.path.getmtime(p)
        if m <= best_m:
            continue
        ok_cwd, good = False, 0
        with open(p, errors="replace") as f:
            for i, ln in enumerate(f):
                try:
                    e = json.loads(ln)
                except Exception:
                    continue
                if i < 10 and e.get("type") == "session":
                    if os.path.abspath(e.get("cwd", "")) == tcwd:
                        ok_cwd = True
                    else:
                        break
                if e.get("type") == "message":
                    msg = e.get("message", {})
                    if msg.get("role") == "assistant" and not msg.get("errorMessage"):
                        good += 1
        if ok_cwd and good > 0:
            best_m, best_p = m, p
    except Exception:
        pass
if best_p:
    print(best_p)
"""
    if is_pi_slot(slot):
        info = remote_info(slot)
        sdir = f"{info['root']}/.pi/agent/sessions/omp{slot}/{target}"
        tcwd = f"{info['root']}/{target}"
        proc = subprocess.run(
            ["ssh", *SSH_OPTS, info["ssh_host"], "python3", "-", sdir, tcwd],
            input=code, text=True, capture_output=True, timeout=20,
        )
        return (proc.stdout or "").strip()
    if is_remote(slot):
        info = remote_info(slot)
        sdir = f"{info['root']}/.hunt-runner/sessions/omp{slot}/{target}"
        tcwd = f"{info['root']}/{target}"
        proc = subprocess.run(
            ["ssh", *SSH_OPTS, info["ssh_host"], "python3", "-", sdir, tcwd],
            input=code, text=True, capture_output=True, timeout=20,
        )
        return (proc.stdout or "").strip()
    else:
        sdir = str(SESSIONS_DIR / f"omp{slot}" / target)
        tcwd = str(ROOT / target)
        proc = subprocess.run(
            ["python3", "-", sdir, tcwd],
            input=code, text=True, capture_output=True, timeout=15,
        )
        return (proc.stdout or "").strip()


PI_REKICK_THROTTLE_S = 120
PI_REKICK_STREAK_WINDOW_S = 900


def pi_rekick(slot: int, pane_id: str, pfile: str, state: dict) -> bool:
    """Re-kickstart the pi worker by re-submitting its directive prompt.

    pi has no /loop: an idle/blocked pi means the directive turn ended or the
    provider call failed, so the orchestrator re-submits the prompt file the
    same way the launch did. Throttled per pane (120s) with a 3-strike backoff;
    the strike streak only counts re-kicks within 15 minutes of each other, so
    a slot that recovers and works for hours is not orphaned by old strikes.
    """
    now = time.time()
    rk = state.setdefault("rekick", {})
    if now - rk.get(pane_id, 0) < PI_REKICK_THROTTLE_S:
        return False
    if rk.get(pane_id + ":c", 0) >= 3 and now - rk.get(pane_id + ":t", 0) < PI_REKICK_STREAK_WINDOW_S:
        return False  # backed off for the operator within this strike streak
    try:
        herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
        time.sleep(0.4)
        # Pane-level submission (same path as the omp re-kick): types the
        # prompt file path into the pi TUI and submits it. Robust even when
        # herdr's agent record is in the degraded post-timeout shape where
        # name-addressed `agent prompt` can fail with agent_not_found.
        herdr_cmd(slot, "pane", "send-text", pane_id, pfile)
        time.sleep(0.4)
        herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
    except Exception as e:
        print(f"pi re-kick failed on {pane_id}: {e}", flush=True)
        rk[pane_id + ":c"] = rk.get(pane_id + ":c", 0) + 1
        rk[pane_id + ":t"] = now
        return False
    c = rk.get(pane_id + ":c", 0) + 1 if now - rk.get(pane_id + ":t", 0) <= PI_REKICK_STREAK_WINDOW_S else 1
    rk[pane_id + ":c"] = c
    rk[pane_id + ":t"] = now
    rk[pane_id] = now
    rk[pane_id + ":a"] = "pi_prompt"
    if c >= 3:
        print(f"pi re-kick strike 3 on {pane_id}; backing off for operator", flush=True)
    return True


def find_pi_session(slot: int, target: str) -> str:
    info = remote_info(slot)
    base = f"{info['root']}/.pi/agent/sessions"
    globs = f"'{base}/pi/{target}'/*.jsonl '{base}/omp{slot}/{target}'/*.jsonl"
    try:
        proc = subprocess.run(
            ["ssh", *SSH_OPTS, info["ssh_host"], f"ls -t {globs} 2>/dev/null | head -1"],
            text=True, capture_output=True, timeout=15,
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


def launch_worker_in_herdr(slot: int, target: str, state: dict) -> dict:
    if not is_remote(slot) and slot in (state.get("hc_slots") or []):
        return hc_launch(slot, target, state)
    remote = is_remote(slot)
    model = state.get("model") or DEFAULT_MODEL
    prov = provider_for(slot)
    mspec = model_spec_for(slot, model)

    if is_pi_slot(slot):
        info = remote_info(slot)
        if remote:
            sync_to_remote(slot, target)
        cwd = f"{info['root']}/{target}"
        session_dir = f"{info['root']}/.pi/agent/sessions/{agent_name(slot)}/{target}"
        subprocess.run(
            ["ssh", *SSH_OPTS, info["ssh_host"], f"mkdir -p '{session_dir}'"],
            check=True, timeout=20,
        )
    else:
        if remote:
            sync_to_remote(slot, target)
        cwd = f"{REMOTE_ROOT}/{target}" if remote else str(ROOT / target)
        session_dir = (
            f"{REMOTE_ROOT}/.hunt-runner/sessions/omp{slot}/{target}" if remote
            else str(SESSIONS_DIR / f"omp{slot}" / target)
        )
        if remote:
            subprocess.run(
                ["ssh", *SSH_OPTS, REMOTE_HOST, f'mkdir -p "{session_dir}"'],
                check=True, timeout=20,
            )

    prompt_file = write_worker_prompt(slot, target)

    # Close ANY existing workspaces labeled omp{slot}:* on this host before creating the new one!
    prev = (state.get("workers") or {}).get(str(slot)) or {}
    old_ws = prev.get("workspace_id")
    existing_wss = list_workspaces(slot) or {}
    to_close = set()
    if old_ws and old_ws in existing_wss:
        to_close.add(old_ws)
    for wid, wobj in existing_wss.items():
        lbl = str(wobj.get("label") or "")
        if lbl.startswith(f"{agent_name(slot)}:") or (is_pi_slot(slot) and lbl.startswith(f"omp{slot}:")):
            to_close.add(wid)
    for wid in to_close:
        herdr_cmd(slot, "workspace", "close", wid)

    label = f"{agent_name(slot)}:{target[:26]}"
    env_args = [
        "--env", f"JAVA_HOME=/home/thinh/.local/jdk21",
        "--env", f"SECLISTS_DIR=/home/thinh/SecLists",
        "--env", f"GOG_KEYRING_BACKEND=file",
        "--env", f"GOG_KEYRING_PASSWORD=1",
    ]
    if remote:
        env_args.extend(["--env", "DISPLAY=:99"])

    ws_res = herdr_cmd(
        slot,
        "workspace", "create",
        "--cwd", cwd,
        "--label", label,
        *env_args,
        "--no-focus",
    )
    res_obj = ws_res.get("result") or {}
    ws_id = (res_obj.get("workspace") or {}).get("workspace_id")
    pane_id = (res_obj.get("root_pane") or {}).get("pane_id")
    if not ws_id or not pane_id:
        raise RuntimeError(f"Failed to create Herdr workspace for omp{slot}: {ws_res}")

    try:
        # Wait briefly until interactive shell prompt settles before agent start
        herdr_cmd(slot, "pane", "wait-output", pane_id, "--regex", r"(❯|\$|#|>)", "--timeout", "10000", timeout=15)
        time.sleep(0.3)

        if is_pi_slot(slot):
            pi_args = [
                "--model", f"nvidia/{re.sub(r'^[a-z0-9-]+/', '', model)}",
                "--session-dir", session_dir,
                "--approve",
                "--tools", "*",
            ]
            resume = find_pi_session(slot, target)
            if resume:
                pi_args.extend(["--session", resume])
            start_res: dict = {}
            for attempt in range(3):
                start_res = herdr_cmd(
                    slot,
                    "agent", "start", agent_name(slot),
                    "--kind", "pi",
                    "--pane", pane_id,
                    "--timeout", "90000",
                    "--", *pi_args, prompt_file,
                    timeout=120,
                )
                err = (start_res or {}).get("error")
                if start_res and not err:
                    break
                # herdr's pi readiness probe can time out while pi is actually
                # booting; verify via the agent list before retrying (a blind
                # retry would type the pi command into the running TUI).
                time.sleep(5)
                ag_now = (list_agents(slot) or {}).get(agent_name(slot))
                if ag_now and ag_now.get("pane_id") == pane_id:
                    start_res = {"result": {"adopted_after_timeout": True}}
                    break
                if err and err.get("code") not in ("timeout",):
                    time.sleep(3 * (attempt + 1))
            if not start_res or "error" in start_res:
                ag_now = (list_agents(slot) or {}).get(agent_name(slot))
                if not (ag_now and ag_now.get("pane_id") == pane_id):
                    raise RuntimeError(f"Failed to start pi in {pane_id}: {start_res}")
        else:
            if remote:
                config_path = f"/home/thinh/.omp/agent/profiles/{prov}.yml"
            else:
                config_path = str(Path.home() / ".omp" / "agent" / "profiles" / f"{prov}.yml")
            omp_args = [
                "--config", config_path,
                "--model", mspec,
                "--cwd", cwd,
                "--session-dir", session_dir,
                "--motion", "none",
                "--auto-approve",
            ]
            resume_file = find_resumable_jsonl(slot, target)
            if resume_file:
                omp_args.extend(["--resume", resume_file])
            start_res: dict = {}
            for attempt in range(3):
                start_res = herdr_cmd(
                    slot,
                    "agent", "start", f"omp{slot}",
                    "--kind", "omp",
                    "--pane", pane_id,
                    "--timeout", "45000",
                    "--", *omp_args,
                    timeout=60,
                )
                if start_res and "error" not in start_res:
                    break
                time.sleep(3 * (attempt + 1))
            if not start_res or "error" in start_res:
                raise RuntimeError(f"Failed to start omp{slot} in {pane_id}: {start_res}")
            loop_cmd = loop_command(prompt_file)
            herdr_cmd(slot, "agent", "prompt", f"omp{slot}", loop_cmd, timeout=20)
    except Exception:
        # Never leave an empty shell workspace behind if agent start fails!
        try:
            herdr_cmd(slot, "workspace", "close", ws_id)
        except Exception:
            pass
        raise

    info = {
        "slot": slot,
        "remote": remote,
        "target": target,
        "workspace_id": ws_id,
        "pane_id": pane_id,
        "started_at": time.time(),
        "prompt_file": prompt_file,
        "backend": "pi" if is_pi_slot(slot) else "omp",
        "ssh_host": remote_info(slot)["ssh_host"] if remote else "local",
        "root": remote_info(slot)["root"] if remote else str(ROOT),
        "herdr_machine": remote_info(slot)["herdr_machine"] if remote else None,
    }
    state.setdefault("workers", {})[str(slot)] = info
    state.setdefault("paused", {})[str(slot)] = False
    return info


def active_slots_set(local_agents: dict | None, remote_agents: dict | None) -> set[int]:
    live = set()
    if local_agents is not None:
        for s in range(3):
            if f"omp{s}" in local_agents:
                live.add(s)
    if remote_agents is not None:
        for s in range(3, 7):
            if f"omp{s}" in remote_agents:
                live.add(s)
    return live


def cmd_ensure(slots: list[int]) -> None:
    ensure_dirs()
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = load_state()
        local_ag = combined_local_agents(state)
        remote_ag = combined_remote_agents()
        live = active_slots_set(local_ag, remote_ag)

        launched = []
        host_unreachable = []
        missing_agent = []
        for slot in sorted(slots):
            ag_map = local_ag if not is_remote(slot) else list_agents(slot)
            if ag_map is None:
                # Host unreachable: leave the slot alone; never relaunch/re-kick
                # a worker we cannot actually see.
                host_unreachable.append(slot)
                continue
            state.setdefault("paused", {})[str(slot)] = False
            if agent_name(slot) in ag_map:
                ag = ag_map[agent_name(slot)]
                winfo = (state.get("workers") or {}).get(str(slot)) or {}
                pfile = winfo.get("prompt_file")
                tgt = winfo.get("target")
                if tgt and pfile and target_exhausted(slot, tgt):
                    mark_target_done(slot, tgt)
                    live.discard(slot)
                elif ag.get("agent_status") in ("idle", "done"):
                    if tgt and pfile:
                        if is_pi_slot(slot):
                            # pi has no /loop: an idle pi means the directive
                            # turn ended, so re-kickstart it (throttled).
                            pane_id = ag.get("pane_id") or winfo.get("pane_id")
                            if pane_id:
                                pi_rekick(slot, pane_id, pfile, state)
                            continue
                        pane_id = ag.get("pane_id") or winfo.get("pane_id")
                        if pane_id:
                            pr = op(slot, is_hc_slot(slot, state), "pane", "read", pane_id)
                            tail_txt = "\n".join(str(pr.get("_text", "")).splitlines()[-40:])
                            if "Loop paused" in tail_txt:
                                herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
                                time.sleep(0.3)
                                herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                                herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                                time.sleep(0.3)
                                herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                                herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                            elif "Loop mode disabled" in tail_txt:
                                herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
                                time.sleep(0.3)
                                herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                                herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                        # Running/unknown loop state: leave it alone.
                        continue
                    else:
                        continue
                else:
                    continue
            else:
                # No agent visible. If this slot already owns a live target, let
                # reconcile handle it with a missing-agent cooldown instead of
                # claiming a different target and spawning a duplicate worker.
                winfo0 = (state.get("workers") or {}).get(str(slot)) or {}
                tgt0 = winfo0.get("target")
                if tgt0 and not (tgt0 and winfo0.get("prompt_file") and target_exhausted(slot, tgt0)):
                    missing_agent.append(slot)
                    continue
                target = claim_next_target(slot, live, state)
            if not target:
                continue
            live.add(slot)
            info = launch_worker_in_herdr(slot, target, state)
            save_state(state)
            launched.append(f"{agent_name(slot)} -> {target} ({info['workspace_id']})")

        for slot in range(3, 7):
            rem_ws = list_workspaces(slot) or {}
            if len(rem_ws) > 1:
                for wid, winfo in rem_ws.items():
                    if winfo.get("label") == "~" and winfo.get("agent_status") == "unknown":
                        herdr_cmd(slot, "workspace", "close", wid)

        save_state(state)
        if launched:
            print("Launched:", ", ".join(launched))
        elif host_unreachable:
            print("Skipped (host unreachable):", " ".join(agent_name(s) for s in host_unreachable))
        elif missing_agent:
            print("Skipped (agent missing; reconcile cooldown):", " ".join(agent_name(s) for s in missing_agent))
        else:
            print("All requested workers already running.")


def cmd_stop(slots: list[int], close_workspace: bool = True) -> None:
    ensure_dirs()
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = load_state()
        local_ag = combined_local_agents(state) or {}
        remote_ag = combined_remote_agents() or {}
        stopped = []
        for slot in sorted(slots):
            state.setdefault("paused", {})[str(slot)] = True
            winfo = (state.get("workers") or {}).get(str(slot)) or {}
            tgt = winfo.get("target")
            if is_remote(slot) and tgt and (ROOT / tgt).is_dir():
                sync_from_remote(slot, tgt)
            ag_map = remote_ag if is_remote(slot) else local_ag
            ag = ag_map.get(agent_name(slot))
            ws_id = (ag or {}).get("workspace_id") or winfo.get("workspace_id")
            if is_hc_slot(slot, state) and close_workspace:
                op(slot, True, "workspace", "close", agent_name(slot))
                stopped.append(agent_name(slot))
            elif close_workspace and ws_id:
                herdr_cmd(slot, "workspace", "close", ws_id)
                stopped.append(agent_name(slot))
            elif ag:
                op(slot, is_hc_slot(slot, state), "agent", "send-keys", agent_name(slot), "esc")
                stopped.append(f"{agent_name(slot)}(paused)")
            release_claim(slot)
            state.setdefault("workers", {}).pop(str(slot), None)
        save_state(state)
        print("Stopped:", ", ".join(stopped) if stopped else "(none active)")


def resolve_focused_slot() -> tuple[int | None, dict]:
    raw_ctx = os.environ.get("HERDR_PLUGIN_CONTEXT_JSON", "")
    ctx = {}
    if raw_ctx:
        try:
            ctx = json.loads(raw_ctx)
        except Exception:
            ctx = {}
    pane_id = os.environ.get("HERDR_PANE_ID") or ctx.get("pane_id") or ctx.get("focused_pane_id")
    ws_id = os.environ.get("HERDR_WORKSPACE_ID") or ctx.get("workspace_id")
    state = load_state()
    # Match local agents first (plugin actions execute on local server when local is selected)
    for remote in (False, True):
        ag_map = list_agents(remote) or {}
        for name, ag in ag_map.items():
            m = re.match(r"^omp([0-6])$", name)
            if not m:
                continue
            if (pane_id and ag.get("pane_id") == pane_id) or (ws_id and ag.get("workspace_id") == ws_id):
                return int(m.group(1)), state
    return None, state


def cmd_pause(slots: list[int]) -> None:
    """Non-destructive pause: keeps workspace + claim + OMP context open, halts /loop and watchdog."""
    ensure_dirs()
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = load_state()
        local_ag = combined_local_agents(state) or {}
        remote_ag = combined_remote_agents() or {}
        paused_list = []
        for slot in sorted(slots):
            state.setdefault("paused", {})[str(slot)] = True
            ag_map = remote_ag if is_remote(slot) else local_ag
            ag = ag_map.get(agent_name(slot))
            winfo = (state.get("workers") or {}).get(str(slot)) or {}
            pane_id = (ag or {}).get("pane_id") or winfo.get("pane_id")
            if ag:
                # 1. Interrupt any active LLM turn / tool execution
                herdr_cmd(slot, "agent", "send-keys", agent_name(slot), "esc")
                time.sleep(0.4)
                # 2. If /loop is armed, toggle `/loop` off so it stays idle at prompt until resumed!
                if pane_id:
                    pr = op(slot, is_hc_slot(slot, state), "pane", "read", pane_id)
                    tail_txt = "\n".join(str(pr.get("_text", "")).splitlines()[-8:])
                    if "Loop running" in tail_txt or "Loop paused" in tail_txt:
                        if is_hc_slot(slot, state):
                            op(slot, True, "pane", "send-text", pane_id, "/loop")
                        else:
                            herdr_cmd(slot, "pane", "send-text", pane_id, "/loop")
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
            paused_list.append(agent_name(slot))
        save_state(state)
        print("Paused (workspaces & context preserved):", ", ".join(paused_list))


def cmd_resume(slots: list[int]) -> None:
    """Resume paused workers right where they left off (or launch if closed)."""
    ensure_dirs()
    with open(LOCK_FILE, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        state = load_state()
        local_ag = combined_local_agents(state) or {}
        remote_ag = combined_remote_agents() or {}
        live = active_slots_set(local_ag, remote_ag)
        resumed = []
        for slot in sorted(slots):
            state.setdefault("paused", {})[str(slot)] = False
            ag_map = remote_ag if is_remote(slot) else local_ag
            ag = ag_map.get(agent_name(slot))
            winfo = (state.get("workers") or {}).get(str(slot)) or {}
            pane_id = (ag or {}).get("pane_id") or winfo.get("pane_id")
            tgt = winfo.get("target")
            if ag and pane_id and tgt:
                pfile = winfo.get("prompt_file") or write_worker_prompt(slot, tgt)
                winfo["prompt_file"] = pfile
                if is_hc_slot(slot, state):
                    op(slot, True, "pane", "send-text", pane_id, loop_command(pfile))
                else:
                    herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                    herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                resumed.append(f"{agent_name(slot)} (resumed {tgt})")
            else:
                target = tgt if (tgt and (ROOT / tgt / "target.txt").is_file()) else claim_next_target(slot, live, state)
                if target:
                    live.add(slot)
                    launch_worker_in_herdr(slot, target, state)
                    resumed.append(f"{agent_name(slot)} (launched {target})")
        save_state(state)
        print("Resumed:", ", ".join(resumed) if resumed else "(none)")


def cmd_interrupt_focused() -> None:
    slot, _ = resolve_focused_slot()
    if slot is None:
        print("No omp0-5 worker focused.")
        return
    cmd_pause([slot])


def cmd_resume_focused() -> None:
    slot, _ = resolve_focused_slot()
    if slot is None:
        print("No omp0-5 worker focused.")
        return
    cmd_resume([slot])


def cmd_toggle_focused() -> None:
    slot, state = resolve_focused_slot()
    if slot is None:
        print("No omp0-5 worker focused.")
        return
    if (state.get("paused") or {}).get(str(slot)):
        cmd_resume([slot])
    else:
        cmd_pause([slot])


def cmd_submit_focused() -> None:
    slot, state = resolve_focused_slot()
    if slot is None:
        print("No omp0-5 worker focused.")
        return
    state.setdefault("paused", {})[str(slot)] = True
    save_state(state)
    herdr_cmd(slot, "agent", "send-keys", agent_name(slot), "esc")
    time.sleep(0.6)
    winfo = (state.get("workers") or {}).get(str(slot)) or {}
    tgt = winfo.get("target", "current target")
    if is_remote(slot) and tgt and (ROOT / tgt).is_dir():
        sync_from_remote(slot, tgt)
    msg = (
        f"Operator authorization granted: Stop background loop and submit the validated report in "
        f"report.md for {tgt} now using your computer / browser tools. Stop and notify if MFA or CAPTCHA appears."
    )
    op(slot, is_hc_slot(slot, state), "agent", "prompt", agent_name(slot), msg)
    print(f"Signaled {agent_name(slot)} to submit report.md.")


def cmd_rotate_focused() -> None:
    slot, state = resolve_focused_slot()
    if slot is None:
        print("No omp0-5 worker focused.")
        return
    winfo = (state.get("workers") or {}).get(str(slot)) or {}
    tgt = winfo.get("target")
    if tgt:
        mark_target_done(slot, tgt)
    cmd_stop([slot], close_workspace=True)
    cmd_ensure([slot])


def reconcile_running_workers(state: dict, local_ag: dict | None, remote_ag: dict | None) -> bool:
    live = active_slots_set(local_ag, remote_ag)
    changed = False
    bare_local = detect_bare_restored_slots(False) if local_ag is not None else set()
    bare_remote = detect_bare_restored_slots(True) if remote_ag is not None else set()
    bare_slots = bare_local | bare_remote

    # Sweep any orphan empty shell workspaces labeled `ompN:...` that have no live agent!
    for remote_flag, ag_dict in ((False, local_ag), (True, remote_ag)):
        if ag_dict is None:
            continue
        wss = list_workspaces(remote_flag)
        if not wss:
            continue
        live_ws_ids = {a.get("workspace_id") for a in ag_dict.values() if a.get("workspace_id")}
        for wid, wobj in wss.items():
            lbl = str(wobj.get("label") or "")
            if re.match(r"^(omp[0-5]|pi):", lbl) and wid not in live_ws_ids and wobj.get("agent_status") == "unknown":
                herdr_cmd(remote_flag, "workspace", "close", wid)

    for slot in range(7):
        if (state.get("paused") or {}).get(str(slot)):
            continue
        ag_map = local_ag if not is_remote(slot) else list_agents(slot)
        # CRITICAL: If SSH / socket query to delldeb (or local) failed transiently (`None`),
        # DO NOT assume `ag is None` and DO NOT steal claims or spawn duplicate workspaces!
        if ag_map is None:
            continue
        winfo = (state.get("workers") or {}).get(str(slot))
        ag = ag_map.get(agent_name(slot))
        tgt = (winfo or {}).get("target")
        started_at = float((winfo or {}).get("started_at") or time.time())
        reserved_by_others = {
            v.get("target")
            for k, v in (state.get("workers") or {}).items()
            if k != str(slot) and isinstance(v, dict) and v.get("target")
        }
        if ag is None:
            if tgt and tgt not in reserved_by_others and target_exhausted(slot, tgt):
                mark_target_done(slot, tgt)
                target = claim_next_target(slot, live, state)
                if target:
                    live.add(slot)
                    launch_worker_in_herdr(slot, target, state)
                    changed = True
            elif tgt and tgt not in reserved_by_others and (ROOT / tgt / "target.txt").is_file() and not (ROOT / f"{tgt} (done)").exists():
                # Host is reachable but the agent is gone. Do not relaunch in a
                # tight loop: track when it first disappeared and only restart
                # once after 10 minutes (and at most once per 10 minutes).
                now = time.time()
                missing = state.setdefault("missing_since", {})
                last = state.setdefault("relaunch_at", {})
                if str(slot) not in missing:
                    missing[str(slot)] = now
                if now - missing[str(slot)] >= 600 and now - last.get(str(slot), 0) >= 600:
                    live.add(slot)
                    launch_worker_in_herdr(slot, tgt, state)
                    changed = True
                    last[str(slot)] = now
                    missing.pop(str(slot), None)
                # otherwise: wait; the worker may still be coming up / host flapping
            else:
                target = claim_next_target(slot, live, state)
                if target:
                    live.add(slot)
                    launch_worker_in_herdr(slot, target, state)
                    changed = True
        else:
            # Self-heal workers bare-restored by Herdr without their `--config` profile!
            if slot in bare_slots and tgt and (ROOT / tgt / "target.txt").is_file() and not (ROOT / f"{tgt} (done)").exists():
                launch_worker_in_herdr(slot, tgt, state)
                changed = True
                continue

            # Self-heal any duplicate target assignment across two live slots
            if tgt in reserved_by_others:
                other_starts = [
                    float(v.get("started_at") or 0)
                    for k, v in (state.get("workers") or {}).items()
                    if k != str(slot) and isinstance(v, dict) and v.get("target") == tgt
                ]
                if other_starts and started_at > min(other_starts):
                    new_tgt = claim_next_target(slot, live, state)
                    if new_tgt:
                        launch_worker_in_herdr(slot, new_tgt, state)
                        changed = True
                        continue

            if tgt and target_exhausted(slot, tgt):
                mark_target_done(slot, tgt)
                live.discard(slot)
                target = claim_next_target(slot, live, state)
                if target:
                    live.add(slot)
                    launch_worker_in_herdr(slot, target, state)
                    changed = True
                continue

            if ag.get("agent_status") in ("idle", "done", "blocked") and (time.time() - started_at) > 25:
                # omp idle/done/blocked: only act when the pane shows a concrete
                # loop/provider failure. Never close/restart the workspace; the
                # agent transcript and claim stay intact.
                pane_id = ag.get("pane_id") or winfo.get("pane_id")
                if not pane_id:
                    continue
                pr = op(slot, is_hc_slot(slot, state), "pane", "read", pane_id)
                tail_txt = "\n".join(str(pr.get("_text", "")).splitlines()[-40:])
                pfile = winfo.get("prompt_file") if winfo else None
                if is_pi_slot(slot):
                    # pi has no /loop markers: idle/done always means re-kick.
                    if pfile:
                        pi_rekick(slot, pane_id, pfile, state)
                    continue
                if ag.get("agent_status") in ("idle", "done"):
                    if "Loop paused" in tail_txt:
                        if pfile:
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
                            time.sleep(0.3)
                            herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                            time.sleep(0.3)
                            herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                            changed = True
                    elif "Loop mode disabled" in tail_txt:
                        if pfile:
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
                            time.sleep(0.3)
                            herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                            changed = True
                    elif "/loop" in tail_txt:
                        # /loop is already typed at the prompt but the agent is
                        # idle: submit it. The key must be capital Enter for
                        # herdr's key parser (lowercase enter is ignored).
                        if pfile:
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")
                            changed = True
                    # running / no loop marker: leave it; do not restart.
                    continue
                if ag.get("agent_status") != "blocked":
                    continue
                if not pfile:
                    continue
                markers = ("Retry failed after", "429", " 524 ", "524 ",
                           "retry-after", "cf-error", "Loop paused", "Loop mode disabled",
                           "Request timed out")
                if not any(m in tail_txt for m in markers):
                    # Blocked on something else (approval, prompt, tool): leave it.
                    continue
                if is_pi_slot(slot):
                    pi_rekick(slot, pane_id, pfile, state)
                    continue
                now = time.time()
                rk = state.setdefault("rekick", {})
                if now - rk.get(pane_id, 0) >= 120:
                    if "Loop paused" in tail_txt:
                        action = "loop_twice"
                    elif "Loop mode disabled" in tail_txt:
                        action = "loop_once"
                    else:
                        action = "loop_once"
                    if rk.get(pane_id + ":a") == action:
                        rk[pane_id + ":c"] = rk.get(pane_id + ":c", 0) + 1
                    else:
                        rk[pane_id + ":c"] = 1
                    if rk[pane_id + ":c"] >= 3:
                        # Do NOT restart. Log and back off so the watchdog can
                        # keep the claim/workspace intact for a human/operator.
                        print(f"re-kick attempt 3 failed on {pane_id}; leaving agent running for operator", flush=True)
                        rk[pane_id + ":a"] = ""
                        rk[pane_id + ":c"] = 0
                        rk[pane_id + ":blocked"] = now
                        changed = True
                        continue

                    def _send_loop():
                        if is_hc_slot(slot, state):
                            op(slot, True, "pane", "send-text", pane_id, loop_command(pfile))
                        else:
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "ctrl+u")
                            time.sleep(0.4)
                            herdr_cmd(slot, "pane", "send-text", pane_id, loop_command(pfile))
                            time.sleep(0.4)
                            herdr_cmd(slot, "pane", "send-keys", pane_id, "Enter")

                    try:
                        if action == "loop_twice":
                            _send_loop()
                            time.sleep(2.5)
                            _send_loop()
                        else:
                            _send_loop()
                    except Exception as e:
                        print(f"re-kick failed on {pane_id}: {e}", flush=True)
                        rk[pane_id + ":c"] = rk.get(pane_id + ":c", 0) + 1
                        continue
                    rk[pane_id] = now
                    rk[pane_id + ":a"] = action
                    changed = True
    return changed


def cmd_watchdog() -> None:
    ensure_dirs()
    try:
        lf = open(LOCK_FILE, "w")
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    try:
        # Verify local herdr server is up
        if not list_workspaces(False) and not list_agents(False):
            st = subprocess.run([HERDR_BIN, "status"], capture_output=True, text=True)
            if "status: running" not in (st.stdout or ""):
                return
        state = load_state()
        local_ag = combined_local_agents(state)
        remote_ag = combined_remote_agents()
        try:
            if reconcile_running_workers(state, local_ag, remote_ag):
                save_state(state)
        except Exception as e:
            # Transient SSH/rsync/herdr failures must not fail the watchdog or
            # trigger a restart storm; the next tick will retry.
            print(f"watchdog transient failure: {e}", flush=True)
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def cmd_event() -> None:
    raw_ev = os.environ.get("HERDR_PLUGIN_EVENT_JSON", "")
    if not raw_ev:
        return
    try:
        ev = json.loads(raw_ev)
    except Exception:
        return
    ev_kind = ev.get("event", "")
    data = ev.get("data") or {}
    status = str(data.get("agent_status") or "").lower()
    if ev_kind in ("pane_agent_status_changed", "pane.agent_status_changed") and status not in ("idle", "done"):
        return

    ensure_dirs()
    try:
        lf = open(LOCK_FILE, "w")
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return

    try:
        state = load_state()
        local_ag = combined_local_agents(state)
        remote_ag = combined_remote_agents()
        try:
            if reconcile_running_workers(state, local_ag, remote_ag):
                save_state(state)
        except Exception as e:
            print(f"event transient failure: {e}", flush=True)
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def cmd_dashboard() -> None:
    state = load_state()
    local_ag = combined_local_agents(state) or {}
    remote_ag = combined_remote_agents() or {}
    done_cnt = sum(1 for e in os.listdir(ROOT) if e.endswith(" (done)"))
    active_tgts = {
        (state.get("workers") or {}).get(str(s), {}).get("target")
        for s in range(7)
    }
    rem_targets = [t for t in sorted_unfinished_targets() if t not in active_tgts]
    print("\033[1;36m━━━ HERDR 6-WORKER FLEET STATUS ━━━\033[0m")
    print(f"Completed: \033[32m{done_cnt}\033[0m   Active: \033[36m{len([x for x in active_tgts if x])}\033[0m   Queued: \033[33m{len(rem_targets)}\033[0m   Model: {state.get('model', DEFAULT_MODEL)}\n")
    print(f"{'WORKER':<8} {'HOST':<9} {'STATE':<10} {'PAUSED':<8} {'WORKSPACE':<10} {'TARGET'}")
    print("─" * 86)
    for slot in range(7):
        host = ("delldeb" if slot < 6 else "lenovo") if is_remote(slot) else "local"
        ag_map = remote_ag if is_remote(slot) else local_ag
        ag = ag_map.get(agent_name(slot))
        winfo = (state.get("workers") or {}).get(str(slot)) or {}
        st = (ag or {}).get("agent_status") or "stopped"
        if (ag or {}).get("backend") == "hc":
            ws = f"hc:{ag.get('pane_id') or 'omp' + str(slot)}"
        else:
            ws = (ag or {}).get("workspace_id") or winfo.get("workspace_id") or "-"
        paused = "yes" if (state.get("paused") or {}).get(str(slot)) else "no"
        tgt = winfo.get("target") or "-"
        col = "\033[32m" if st == "working" else ("\033[33m" if st in ("idle", "done") else "\033[31m")
        print(f"omp{slot:<5} {host:<9} {col}{st:<10}\033[0m {paused:<8} {ws:<10} {tgt}")
    print("\nNext 5 queued:", ", ".join(rem_targets[:5]))
    print("\nPress Enter or Esc to close.")
    try:
        input()
    except EOFError:
        time.sleep(2)


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else "ensure"
    arg_slots = [int(x) for x in sys.argv[2:] if x.isdigit() and 0 <= int(x) <= 6]
    if action == "ensure":
        cmd_ensure(arg_slots or [0, 1, 2, 3, 4, 5, 6])
    elif action == "pause":
        cmd_pause(arg_slots or [0, 1, 2, 3, 4, 5, 6])
    elif action == "resume":
        cmd_resume(arg_slots or [0, 1, 2, 3, 4, 5, 6])
    elif action == "stop":
        cmd_stop(arg_slots or [0, 1, 2, 3, 4, 5, 6])
    elif action in ("interrupt-focused", "pause-focused"):
        cmd_interrupt_focused()
    elif action == "resume-focused":
        cmd_resume_focused()
    elif action == "toggle-focused":
        cmd_toggle_focused()
    elif action == "submit-focused":
        cmd_submit_focused()
    elif action == "rotate-focused":
        cmd_rotate_focused()
    elif action == "event":
        cmd_event()
    elif action == "watchdog":
        cmd_watchdog()
    elif action == "dashboard":
        cmd_dashboard()
    else:
        raise SystemExit(f"Unknown action: {action}")


if __name__ == "__main__":
    main()
