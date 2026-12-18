#!/usr/bin/env python3
"""Safe, zero-dependency AI Issue Auto-Fix Agent for GitHub Actions.

Flow:
1. Reads GitHub Issue title & body (with LyDeck AI triage context).
2. Stage 1: Asks configured OpenAI-compatible LLM to pick up to 6 relevant source files.
3. Stage 2: Reads those files, asks LLM for exact JSON search-and-replace edits + PR summary.
4. Enforces strict path safety (blocks .github/, Dockerfile, traversal outside repo).
5. Applies edits and runs `python -m unittest discover -v`.
6. If tests fail, feeds failure output back to LLM for up to 2 self-correction rounds.
7. Writes structured result JSON (`autofix-result.json`) for the GitHub Action to open a PR
   or comment diagnostic feedback on the Issue.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request

ROOT = Path(os.getenv("GITHUB_WORKSPACE", ".")).resolve()
BLOCKED_PREFIXES = (".github/", ".git/", "scripts/ai_autofix_agent.py")
BLOCKED_FILES = {"Dockerfile", ".gitignore"}
ALLOWED_SUFFIXES = (".py", ".html", ".js", ".css", ".md", ".yml", ".yaml", ".json")
MAX_FILES_READ = 6
MAX_FILE_CHARS = 24000
MAX_ROUNDS = 2


def _llm_chat(messages, timeout=90):
    api_key = (os.getenv("AI_API_KEY") or os.getenv("OPENAI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Missing AI_API_KEY (or OPENAI_API_KEY / GEMINI_API_KEY) secret in GitHub repository")
    base_url = (os.getenv("AI_BASE_URL") or "").strip().rstrip("/")
    model = (os.getenv("AI_MODEL") or "").strip()
    if not base_url:
        if os.getenv("GEMINI_API_KEY") and not os.getenv("OPENAI_API_KEY") and not os.getenv("AI_API_KEY"):
            base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
            model = model or "gemini-2.5-flash"
        else:
            base_url = "https://api.openai.com/v1"
            model = model or "gpt-4o-mini"
    elif not model:
        model = "gpt-4o-mini"

    payload = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.15,
        "max_tokens": 4096,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "LyDeck-AutoFix-Agent/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"LLM API HTTP {exc.code}: {body}") from exc
    content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError("LLM returned empty response")
    return content, model


def _extract_json(text):
    raw = str(text or "").strip()
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw)
    if m:
        raw = m.group(1)
    else:
        s = raw.find("{")
        e = raw.rfind("}")
        if s >= 0 and e > s:
            raw = raw[s : e + 1]
    return json.loads(raw)


def _list_repo_files():
    out = []
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT).as_posix()
        if any(rel.startswith(bp) for bp in (".git/", "__pycache__/", "static/terminal-vendor/")):
            continue
        if rel.endswith(ALLOWED_SUFFIXES):
            out.append(rel)
    return out[:220]


def _is_safe_edit_path(rel_path):
    clean = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
    if not clean or ".." in clean.split("/"):
        return False, ""
    if clean in BLOCKED_FILES or any(clean.startswith(bp) for bp in BLOCKED_PREFIXES):
        return False, ""
    if not clean.endswith(ALLOWED_SUFFIXES):
        return False, ""
    target = (ROOT / clean).resolve()
    try:
        target.relative_to(ROOT)
    except ValueError:
        return False, ""
    return True, clean


def apply_edits(edits):
    """Apply exact search-and-replace hunks atomically (all-or-nothing) with strict path checks."""
    if not isinstance(edits, list) or not edits:
        raise ValueError("No edits proposed by AI agent")
    staged = {}
    summary = []
    for item in edits[:16]:
        if not isinstance(item, dict):
            continue
        ok, rel = _is_safe_edit_path(item.get("path"))
        if not ok:
            raise ValueError(f"Blocked unsafe edit path: {item.get('path')}")
        fpath = ROOT / rel
        if not fpath.is_file():
            raise ValueError(f"Target file does not exist: {rel}")
        text = staged.get(rel)
        if text is None:
            text = fpath.read_text(encoding="utf-8")
        target = str(item.get("target") or "")
        replacement = str(item.get("replacement") or "")
        if not target or target not in text:
            raise ValueError(f"Exact target snippet not found in {rel}")
        if text.count(target) > 1:
            raise ValueError(f"Target snippet is ambiguous (matched multiple times) in {rel}")
        staged[rel] = text.replace(target, replacement, 1)
        summary.append(rel)
    if not staged:
        raise ValueError("No valid edits to apply")
    for rel, content in staged.items():
        (ROOT / rel).write_text(content, encoding="utf-8")
    return sorted(set(summary))


def _git_reset_working_tree():
    subprocess.run(["git", "checkout", "--", "."], cwd=ROOT, check=False)


def _run_tests():
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-v"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode == 0, output[-4000:]


def run_autofix(issue_number, issue_title, issue_body):
    files = _list_repo_files()
    # Stage 1: Locate candidate files
    locate_prompt = (
        "You are an expert Python/Flask/JS engineer fixing a bug in the LyDeck Docker management panel.\n"
        f"GitHub Issue #{issue_number}: {issue_title}\n\n"
        f"Issue Description:\n{issue_body[:4000]}\n\n"
        f"Repository files:\n" + "\n".join(files) + "\n\n"
        f"Return STRICT JSON only: {{\"files\": [\"path1\", ...], \"hypothesis\": \"brief root cause\"}} "
        f"(at most {MAX_FILES_READ} most relevant files)."
    )
    raw1, model = _llm_chat([{"role": "user", "content": locate_prompt}])
    plan = _extract_json(raw1)
    chosen = []
    for f in (plan.get("files") or [])[:MAX_FILES_READ]:
        ok, rel = _is_safe_edit_path(f)
        if ok and (ROOT / rel).is_file() and rel not in chosen:
            chosen.append(rel)
    if not chosen:
        return {"ok": False, "model": model, "reason": "AI did not select any valid repository files", "hypothesis": plan.get("hypothesis", "")}

    file_blobs = []
    for rel in chosen:
        content = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")[:MAX_FILE_CHARS]
        file_blobs.append(f"=== FILE: {rel} ===\n{content}")
    context_str = "\n\n".join(file_blobs)

    history = [
        {
            "role": "system",
            "content": (
                "You are an autonomous bug-fix coding agent for LyDeck (Flask + vanilla JS + unittest). "
                "Output STRICT JSON only with schema: "
                "{\"summary\": \"short PR title\", \"analysis\": \"root cause & fix explanation in Chinese\", "
                "\"edits\": [{\"path\": \"rel/path\", \"target\": \"exact unique existing code\", \"replacement\": \"new code\"}]}. "
                "Keep edits minimal, safe, and backwards-compatible with all existing tests. Never modify .github/ or Dockerfile."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Fix GitHub Issue #{issue_number}: {issue_title}\n\n"
                f"Issue details:\n{issue_body[:4000]}\n\n"
                f"Relevant source files:\n{context_str}"
            ),
        },
    ]

    last_error = ""
    for attempt in range(1, MAX_ROUNDS + 1):
        _git_reset_working_tree()
        raw_patch, model = _llm_chat(history)
        history.append({"role": "assistant", "content": raw_patch})
        try:
            patch_doc = _extract_json(raw_patch)
            changed_files = apply_edits(patch_doc.get("edits"))
        except Exception as exc:
            last_error = f"Attempt {attempt} patch apply failed: {exc}"
            history.append({"role": "user", "content": f"Your JSON/patch failed to apply: {exc}. Return corrected STRICT JSON."})
            continue

        passed, test_out = _run_tests()
        if passed:
            return {
                "ok": True,
                "model": model,
                "attempt": attempt,
                "summary": str(patch_doc.get("summary") or f"fix: resolve issue #{issue_number}")[:100],
                "analysis": str(patch_doc.get("analysis") or plan.get("hypothesis") or ""),
                "changed_files": changed_files,
                "test_tail": test_out[-1200:],
            }
        last_error = f"Attempt {attempt} tests failed:\n{test_out[-1800:]}"
        history.append({
            "role": "user",
            "content": f"Tests failed after applying your patch:\n{test_out[-2000:]}\nPlease fix and output full corrected STRICT JSON.",
        })

    _git_reset_working_tree()
    return {
        "ok": False,
        "model": model,
        "reason": last_error or "Auto-fix failed after retries",
        "hypothesis": str(plan.get("hypothesis") or ""),
    }


def main():
    issue_num = os.getenv("ISSUE_NUMBER", "0").strip()
    issue_title = os.getenv("ISSUE_TITLE", "").strip()
    issue_body = os.getenv("ISSUE_BODY", "").strip()
    result_path = Path(os.getenv("AUTOFIX_RESULT_PATH", "autofix-result.json"))
    try:
        res = run_autofix(issue_num, issue_title, issue_body)
    except Exception as exc:
        res = {"ok": False, "reason": str(exc)}
    result_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": res.get("ok"), "changed_files": res.get("changed_files", []), "reason": res.get("reason", "")}, ensure_ascii=False))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
