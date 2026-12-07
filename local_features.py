import pathlib
import re
import subprocess
import tempfile

from moonveil_detector import detect as detect_moonveil


def detect_local(source: str) -> dict:
    moonveil = detect_moonveil(source)
    if moonveil.detected:
        result = moonveil.as_dict()
        result["obfuscator"] = "MoonVeil"
        return result
    try:
        import sys
        deobf_root = pathlib.Path(__file__).resolve().parent / "deobf"
        if str(deobf_root) not in sys.path:
            sys.path.insert(0, str(deobf_root))
        import obfuscators
        score, plugin = obfuscators.scores(source)[0]
        if score >= 0.5:
            return {
                "detected": True,
                "confidence": score,
                "evidence": [f"local {plugin.label} detector"],
                "obfuscator": plugin.label,
                "source": "local-plugin",
            }
    except Exception:
        pass
    return {
        "detected": False,
        "confidence": 0.0,
        "evidence": [],
        "obfuscator": "unknown",
        "source": "local-static",
    }


def preserve_moonveil_comments(source: str) -> str:
    comments = []
    for line in (source or "").splitlines():
        if line.lstrip().startswith("--"):
            comments.append(re.sub(r"luraph", "protector", line, flags=re.I).rstrip())
    return "\n".join(comments) + ("\n\n" if comments else "")


def strip_lua_comments(source: str) -> str:
    from bot_features import strip_lua_comments as strip
    return strip(source)


def run_luast(source: str, luajit: pathlib.Path, timeout: int = 60) -> tuple[str, dict]:
    import sys
    luast_root = pathlib.Path(__file__).resolve().parent / "luast_upstream"
    if str(luast_root) not in sys.path:
        sys.path.insert(0, str(luast_root))
    from luau_recover.pipeline import Pipeline
    code, report = Pipeline(max_iterations=15).run(source, aggressive=True)
    stats = report.as_dict()
    code = strip_lua_comments(code).strip() + "\n"
    stats["comments_removed"] = True
    stats["luajit_checked"] = False
    runtime = pathlib.Path(luajit)
    if runtime.is_file():
        with tempfile.TemporaryDirectory(prefix="luast-") as tmp:
            src_path = pathlib.Path(tmp) / "output.lua"
            check_path = pathlib.Path(tmp) / "syntax_check.lua"
            src_path.write_text(code, encoding="utf-8")
            check_path.write_text("local fn, err = loadfile(arg[1]); assert(fn, err); print('syntax-ok')\n", encoding="utf-8")
            try:
                result = subprocess.run([str(runtime), str(check_path), str(src_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=max(5, int(timeout)), check=False)
                stats["luajit_checked"] = result.returncode == 0
                if result.returncode != 0:
                    stats["luajit_diagnostic"] = (result.stderr or result.stdout or "syntax check failed")[-500:]
            except (OSError, subprocess.TimeoutExpired) as error:
                stats["luajit_diagnostic"] = str(error)
    else:
        stats["luajit_diagnostic"] = f"LuaJIT not found: {runtime}"
    return code, stats
