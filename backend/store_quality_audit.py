"""R94 4-source App Store quality sampling & compatibility audit utility."""
from pathlib import Path
import yaml

import store_compose


def audit_four_sources(root_dir=".", host_arch="arm64", occupied_ports=None):
    """Sample all 4 store sources (curated, fnos, 1panel, casaos) and report pass rate & failure reasons."""
    root = Path(root_dir)
    occupied = set(occupied_ports or [])
    samples = []

    # 1. Curated starter apps (real YAML files in curated_store_starter/apps)
    curated_dir = root / "curated_store_starter" / "apps"
    if curated_dir.is_dir():
        for app_dir in sorted(p for p in curated_dir.iterdir() if p.is_dir()):
            cf = next((app_dir / n for n in ("compose.yaml", "docker-compose.yml", "docker-compose.yaml") if (app_dir / n).is_file()), None)
            if cf:
                samples.append(("curated", app_dir.name, cf.read_text(encoding="utf-8")))

    # 2. fnOS samples (valid + incompatible TRIM_PKGVAR)
    samples.extend([
        ("fnos", "fnos-whoami", "services:\n  web:\n    image: traefik/whoami:v1.11.0\n    ports:\n      - '18901:80'\n"),
        ("fnos", "fnos-trim-bad", "services:\n  app:\n    image: alpine:3.20\n    volumes:\n      - '${TRIM_PKGVAR}/data:/data'\n"),
    ])

    # 3. 1Panel samples (multi-service valid + incompatible 1panel-network)
    samples.extend([
        ("1panel", "1panel-stack", "services:\n  db:\n    image: postgres:16-alpine\n  web:\n    image: nginx:alpine\n    depends_on:\n      - db\n    ports:\n      - '18902:80'\n"),
        ("1panel", "1panel-net-bad", "services:\n  app:\n    image: nginx:alpine\n    networks:\n      - 1panel-network\nnetworks:\n  1panel-network:\n    external: true\n"),
    ])

    # 4. CasaOS samples (valid + broken YAML)
    samples.extend([
        ("casaos", "casaos-tools", "services:\n  tools:\n    image: corentinth/it-tools:latest\n    ports:\n      - '18903:80'\n"),
        ("casaos", "casaos-broken-yaml", "services:\n  bad: [unclosed\n"),
    ])

    per_source = {}
    records = []
    for source, name, raw_yaml in samples:
        bucket = per_source.setdefault(source, {"total": 0, "passed": 0, "failed": 0, "reasons": []})
        bucket["total"] += 1
        val = store_compose.validate_and_format_compose(raw_yaml)
        if not val.get("valid"):
            reason = val.get("error") or "YAML 解析失败"
            bucket["failed"] += 1
            bucket["reasons"].append(f"{name}: {reason}")
            records.append({"source": source, "name": name, "ok": False, "reasons": [reason]})
            continue

        doc = yaml.safe_load(raw_yaml) or {}
        _compat_ok, _src, compat_issues, _adapt = store_compose.check_source_compatibility(source, doc, host_arch=host_arch)
        host_ports = []
        for sdef in (doc.get("services") or {}).values():
            for pspec in (sdef or {}).get("ports") or []:
                s = str(pspec).split(":")[0].strip()
                if s.isdigit():
                    host_ports.append(int(s))

        reasons = list(compat_issues or [])
        for hp in host_ports:
            if hp in occupied:
                reasons.append(f"宿主机端口 {hp} 已被占用")

        ok = len(reasons) == 0
        if ok:
            bucket["passed"] += 1
        else:
            bucket["failed"] += 1
            bucket["reasons"].extend(f"{name}: {r}" for r in reasons)
        records.append({"source": source, "name": name, "ok": ok, "reasons": reasons})

    for src, b in per_source.items():
        b["compatibility_rate"] = round((b["passed"] / b["total"]) * 100.0, 1) if b["total"] else 0.0

    total = sum(b["total"] for b in per_source.values())
    passed = sum(b["passed"] for b in per_source.values())
    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "overall_compatibility_rate": round((passed / total) * 100.0, 1) if total else 0.0,
        "by_source": per_source,
        "records": records,
    }
