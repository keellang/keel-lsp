import argparse
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import urllib.parse

def _find_keel_root():
    for cand in (os.environ.get("KEEL_REPO"),):
        if cand and pathlib.Path(cand).is_dir():
            return pathlib.Path(cand)
    keel_bin = shutil.which("keel")
    if keel_bin:
        root = pathlib.Path(keel_bin).resolve().parent.parent
        if (root / "std").is_dir():
            return root
    fallback = pathlib.Path(r"D:\projects\keel-lang")
    return fallback if fallback.is_dir() else None

REPO = _find_keel_root()

def file_uri(path):
    return pathlib.Path(path).resolve().as_uri()

def toml_escape_path(path):
    return path.replace("\\", "/")

def make_env(extra=None):
    env = dict(os.environ)
    if REPO is not None:
        if "KEEL_STD_DIR" not in env and (REPO / "std").is_dir():
            env["KEEL_STD_DIR"] = str(REPO / "std")
        if "KEEL_RUNTIME_DIR" not in env and (REPO / "runtime" / "native").is_dir():
            env["KEEL_RUNTIME_DIR"] = str(REPO / "runtime" / "native")
    for k in ("KEEL_GC_STRESS", "KEEL_GC_SHADOW_CHECK", "KEEL_RT_JSON", "KEEL_RT_PROFILE"):
        env.pop(k, None)
    if extra: env.update(extra)
    return env

def write_file(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    pathlib.Path(path).write_text(text, encoding="utf-8")

def lsp_encode(obj):
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw

def lsp_read(stream):
    cl = None; saw = False
    while True:
        line = stream.readline()
        if not line: return None
        s = line.decode("ascii", "replace").rstrip("\r\n")
        if s == "":
            if saw: break
            continue
        saw = True
        if ":" in s:
            k, v = s.split(":", 1)
            if k.strip().lower() == "content-length": cl = int(v.strip())
    if cl is None: return None
    body = stream.read(cl)
    return json.loads(body.decode("utf-8")) if len(body) == cl else None

def suite_lsp_and_gc_soak(keel):
    checks = 0
    with tempfile.TemporaryDirectory(prefix="keel_sh_lsp_") as tmp:
        root = os.path.realpath(tmp)
        dep_dir = os.path.join(root, "dep")
        dep_ov = os.path.join(root, "dep_ov")
        app_dir = os.path.join(root, "app")
        write_file(os.path.join(dep_dir, "keel.toml"), '[package]\nname = "dep"\nversion = "0.1.0"\n')
        write_file(os.path.join(dep_dir, "src/sub.keel"), "pub fn leaf(x: Int) -> Int / {} = x * 3\n")
        write_file(os.path.join(dep_dir, "src/lib.keel"), "pub import module sub\npub fn exported(x: Int) -> Int / {} = sub.leaf(x)\n")
        write_file(os.path.join(dep_ov, "keel.toml"), '[package]\nname = "dep"\nversion = "0.1.0"\n')
        write_file(os.path.join(dep_ov, "src/lib.keel"), "pub fn ov_only() -> Int / {} = 99\n")
        write_file(os.path.join(app_dir, "keel.toml"), '[package]\nname = "app"\nversion = "0.1.0"\n[dependencies]\ndep = { path = "../dep" }\n')
        main_p = os.path.join(app_dir, "src/main.keel")
        main_src = "import package dep\npub fn main() -> Int / {} = dep.exported(10)\n"
        write_file(main_p, main_src)
        main_uri = file_uri(main_p)
        dep_uri = file_uri(os.path.join(dep_dir, "src/lib.keel"))

        # Workspace LSP session via `keel lsp`
        proc = subprocess.Popen([keel], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env())
        try:
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": file_uri(app_dir)}}))
            proc.stdin.flush()
            r1 = lsp_read(proc.stdout)
            assert r1["result"]["serverInfo"]["name"] == "keel-lsp"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": main_uri, "languageId": "keel", "version": 1, "text": main_src}}}))
            proc.stdin.flush()
            d1 = lsp_read(proc.stdout)
            assert d1["params"]["diagnostics"] == []
            checks += 1
            # Cross-package definition
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 2, "method": "textDocument/definition", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 1, "character": 34}}}))
            proc.stdin.flush()
            def_r = lsp_read(proc.stdout)
            assert def_r["result"]["uri"] == dep_uri
            checks += 1
            # .keel/overrides.toml hot-swap
            write_file(os.path.join(app_dir, ".keel/overrides.toml"), f'[overrides]\ndep = {{ path = "{toml_escape_path(dep_ov)}" }}\n')
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": main_uri, "version": 2}, "contentChanges": [{"text": "import package dep\npub fn main() -> Int / {} = dep.ov_only()\n"}]}}))
            proc.stdin.flush()
            d2 = lsp_read(proc.stdout)
            assert d2["params"]["diagnostics"] == []
            checks += 1
            # Regression: deleting & closing an imported module must not panic on qualified type lookup
            helper_p = os.path.join(app_dir, "src/helper.keel")
            write_file(helper_p, "pub record Boxed(v: Int)\n")
            helper_uri = file_uri(helper_p)
            q_main_src = "import module helper\npub fn mk() -> Option[helper.Boxed] / {} = .None\n"
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": helper_uri, "languageId": "keel", "version": 1, "text": "pub record Boxed(v: Int)\n"}}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["params"]["diagnostics"] == []
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": main_uri, "version": 3}, "contentChanges": [{"text": q_main_src}]}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["params"]["diagnostics"] == []
            # Before deletion: qualified type lookup jumps to helper.keel
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 3, "method": "textDocument/definition", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 1, "character": 30}}}))
            proc.stdin.flush()
            def_before_del = lsp_read(proc.stdout)
            while def_before_del.get("id") != 3:
                def_before_del = lsp_read(proc.stdout)
            assert def_before_del["result"]["uri"] == helper_uri, f"expected helper.keel before deletion, got {def_before_del}"
            os.remove(helper_p)
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": helper_uri}}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 4, "method": "textDocument/definition", "params": {"textDocument": {"uri": main_uri}, "position": {"line": 1, "character": 30}}}))
            proc.stdin.flush()
            def_after_del = lsp_read(proc.stdout)
            while def_after_del.get("id") != 4:
                def_after_del = lsp_read(proc.stdout)
            assert def_after_del["result"] is None, f"expected null definition after deleting helper, got {def_after_del}"
            checks += 1
            # Regression: symlinked directory respects unsaved LSP overlay (POSIX)
            if os.name == "posix":
                real_sub = os.path.join(app_dir, "src/real_sub")
                write_file(os.path.join(real_sub, "symmod.keel"), "pub fn val() -> Int / {} = 1\n")
                sym_sub = os.path.join(app_dir, "src/linked")
                os.symlink(real_sub, sym_sub)
                sym_file_uri = "file://" + os.path.join(sym_sub, "symmod.keel")
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": sym_file_uri, "languageId": "keel", "version": 1, "text": "pub fn val() -> Int / {} = 1\npub fn overlay_fn() -> Int / {} = 7\n"}}}))
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 5, "method": "textDocument/documentSymbol", "params": {"textDocument": {"uri": sym_file_uri}}}))
                proc.stdin.flush()
                while True:
                    msg = lsp_read(proc.stdout)
                    if msg.get("id") == 5:
                        break
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": main_uri, "version": 4}, "contentChanges": [{"text": "import module linked.symmod\npub fn main() -> Int / {} = symmod.overlay_fn()\n"}]}}))
                proc.stdin.flush()
                d_sym = lsp_read(proc.stdout)
                while d_sym.get("params", {}).get("uri") != main_uri:
                    d_sym = lsp_read(proc.stdout)
                assert d_sym["params"]["diagnostics"] == [], f"symlinked overlay ignored: {d_sym}"
                checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": {}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "exit", "params": {}}))
            proc.stdin.flush()
            shut = lsp_read(proc.stdout)
            while shut.get("id") != 99:
                shut = lsp_read(proc.stdout)
            assert proc.wait(timeout=15) == 0
            checks += 1
        finally:
            if proc.poll() is None:
                proc.kill()

        # Regression: '?' percent-encoded as %3F in definition URIs + distinct POSIX backslash overlay keys
        if os.name == "posix":
            q_root = os.path.join(root, "a?b")
            q_dep = os.path.join(q_root, "qdep")
            q_app = os.path.join(q_root, "qapp")
            write_file(os.path.join(q_dep, "keel.toml"), '[package]\nname = "qdep"\nversion = "0.1.0"\n')
            q_dep_lib = os.path.join(q_dep, "src/lib.keel")
            write_file(q_dep_lib, "pub fn answer() -> Int / {} = 42\n")
            write_file(os.path.join(q_app, "keel.toml"), '[package]\nname = "qapp"\nversion = "0.1.0"\n[dependencies]\nqdep = { path = "../qdep" }\n')
            q_main_p = os.path.join(q_app, "src/main.keel")
            q_main_src = "import package qdep\npub fn main() -> Int / {} = qdep.answer()\n"
            write_file(q_main_p, q_main_src)
            q_app_uri = "file://" + urllib.parse.quote(q_app)
            q_main_uri = "file://" + urllib.parse.quote(q_main_p)
            proc = subprocess.Popen([keel], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env())
            try:
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": q_app_uri}}))
                proc.stdin.flush()
                assert lsp_read(proc.stdout)["id"] == 1
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": q_main_uri, "languageId": "keel", "version": 1, "text": q_main_src}}}))
                proc.stdin.flush()
                assert lsp_read(proc.stdout)["params"]["diagnostics"] == []
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 2, "method": "textDocument/definition", "params": {"textDocument": {"uri": q_main_uri}, "position": {"line": 1, "character": 34}}}))
                proc.stdin.flush()
                q_def = lsp_read(proc.stdout)
                while q_def.get("id") != 2:
                    q_def = lsp_read(proc.stdout)
                parsed_u = urllib.parse.urlparse(q_def["result"]["uri"])
                assert parsed_u.query == "", f"'?' was not percent-encoded in URI: {q_def['result']['uri']}"
                assert urllib.parse.unquote(parsed_u.path) == q_dep_lib, f"decoded URI mismatch: {parsed_u}"
                # Distinct POSIX overlay keys: opening file://.../src/a%5Cb.keel with broken text must NOT clobber src/a/b.keel
                write_file(os.path.join(q_app, "src/a/b.keel"), "pub fn ok() -> Int / {} = 7\n")
                bs_uri = "file://" + urllib.parse.quote(os.path.join(q_app, "src")) + "/a%5Cb.keel"
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": bs_uri, "languageId": "keel", "version": 1, "text": "pub fn ok() -> Int / {} = \"broken\"\n"}}}))
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 3, "method": "textDocument/documentSymbol", "params": {"textDocument": {"uri": bs_uri}}}))
                proc.stdin.flush()
                while True:
                    m = lsp_read(proc.stdout)
                    if m.get("id") == 3:
                        break
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": q_main_uri, "version": 2}, "contentChanges": [{"text": "import module a.b\npub fn main() -> Int / {} = b.ok()\n"}]}}))
                proc.stdin.flush()
                d_main = lsp_read(proc.stdout)
                while d_main.get("params", {}).get("uri") != q_main_uri:
                    d_main = lsp_read(proc.stdout)
                assert d_main["params"]["diagnostics"] == [], f"a%5Cb.keel overlay clobbered src/a/b.keel: {d_main}"
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": {}}))
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "exit", "params": {}}))
                proc.stdin.flush()
                shut2 = lsp_read(proc.stdout)
                while shut2.get("id") != 99:
                    shut2 = lsp_read(proc.stdout)
                assert proc.wait(timeout=15) == 0
                checks += 2
            finally:
                if proc.poll() is None:
                    proc.kill()

        # Regression: multi-package workspace whose rootUri has no keel.toml (issue #20).
        multi_root = os.path.join(root, "multi_ws")
        pkg_a = os.path.join(multi_root, "pkg_a")
        pkg_b = os.path.join(multi_root, "pkg_b")
        write_file(os.path.join(pkg_a, "keel.toml"), '[package]\nname = "pkg_a"\nversion = "0.1.0"\n[dependencies]\npkg_b = { path = "../pkg_b" }\n')
        write_file(os.path.join(pkg_b, "keel.toml"), '[package]\nname = "pkg_b"\nversion = "0.1.0"\n')
        write_file(os.path.join(pkg_a, "src/helper.keel"), "pub fn answer() -> Int / {} = 42\n")
        a_main_src = "import module helper\nimport package pkg_b\npub fn main() -> Int / {} = helper.answer() + pkg_b.value()\n"
        a_main_p = os.path.join(pkg_a, "src/main.keel")
        write_file(a_main_p, a_main_src)
        write_file(os.path.join(pkg_b, "src/lib.keel"), "pub fn value() -> Int / {} = 7\n")
        b_main_src = "pub fn main() -> Int / {} = 7\n"
        b_main_p = os.path.join(pkg_b, "src/main.keel")
        write_file(b_main_p, b_main_src)
        a_main_uri = file_uri(a_main_p)
        b_main_uri = file_uri(b_main_p)
        a_line = a_main_src.splitlines()[2]
        a_answer_ch = a_line.index("answer")
        a_dot_ch = a_line.index("helper.") + len("helper.")
        proc = subprocess.Popen([keel], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env())
        try:
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"rootUri": file_uri(multi_root)}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["id"] == 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "initialized", "params": {}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": a_main_uri, "languageId": "keel", "version": 1, "text": a_main_src}}}))
            proc.stdin.flush()
            d_a = lsp_read(proc.stdout)
            while d_a.get("params", {}).get("uri") != a_main_uri:
                d_a = lsp_read(proc.stdout)
            assert d_a["params"]["diagnostics"] == [], f"nested package fell back to single-file checking: {d_a}"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 2, "method": "textDocument/definition", "params": {"textDocument": {"uri": a_main_uri}, "position": {"line": 2, "character": a_answer_ch}}}))
            proc.stdin.flush()
            def_a = lsp_read(proc.stdout)
            while def_a.get("id") != 2:
                def_a = lsp_read(proc.stdout)
            assert def_a["result"] is not None, f"definition returned null in nested package: {def_a}"
            assert def_a["result"]["uri"] == file_uri(os.path.join(pkg_a, "src/helper.keel")), f"unexpected definition URI: {def_a}"
            assert "/./" not in def_a["result"]["uri"], f"definition URI not normalized: {def_a}"
            checks += 2
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 3, "method": "textDocument/hover", "params": {"textDocument": {"uri": a_main_uri}, "position": {"line": 2, "character": a_answer_ch}}}))
            proc.stdin.flush()
            hover_a = lsp_read(proc.stdout)
            while hover_a.get("id") != 3:
                hover_a = lsp_read(proc.stdout)
            assert hover_a["result"] is not None and "answer" in hover_a["result"]["contents"]["value"], f"hover failed across modules: {hover_a}"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 4, "method": "textDocument/completion", "params": {"textDocument": {"uri": a_main_uri}, "position": {"line": 2, "character": a_dot_ch}}}))
            proc.stdin.flush()
            comp_a = lsp_read(proc.stdout)
            while comp_a.get("id") != 4:
                comp_a = lsp_read(proc.stdout)
            comp_labels = [item["label"] for item in comp_a["result"]]
            assert "answer" in comp_labels, f"dot alias completion missing helper.answer: {comp_labels}"
            checks += 1
            # Switch to pkg_b and back: per-package snapshots must coexist.
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": b_main_uri, "languageId": "keel", "version": 1, "text": b_main_src}}}))
            proc.stdin.flush()
            d_b = lsp_read(proc.stdout)
            while d_b.get("params", {}).get("uri") != b_main_uri:
                d_b = lsp_read(proc.stdout)
            assert d_b["params"]["diagnostics"] == [], f"pkg_b diagnostics failed: {d_b}"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": a_main_uri, "version": 2}, "contentChanges": [{"text": a_main_src}]}}))
            proc.stdin.flush()
            d_back = lsp_read(proc.stdout)
            while d_back.get("params", {}).get("uri") != a_main_uri:
                d_back = lsp_read(proc.stdout)
            assert d_back["params"]["diagnostics"] == [], f"pkg_a diagnostics regressed after pkg_b switch: {d_back}"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 5, "method": "textDocument/definition", "params": {"textDocument": {"uri": a_main_uri}, "position": {"line": 2, "character": a_answer_ch}}}))
            proc.stdin.flush()
            def_back = lsp_read(proc.stdout)
            while def_back.get("id") != 5:
                def_back = lsp_read(proc.stdout)
            assert def_back["result"] is not None and def_back["result"]["uri"] == file_uri(os.path.join(pkg_a, "src/helper.keel")), f"definition regressed after pkg_b switch: {def_back}"
            checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": {}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "exit", "params": {}}))
            proc.stdin.flush()
            shut3 = lsp_read(proc.stdout)
            while shut3.get("id") != 99:
                shut3 = lsp_read(proc.stdout)
            assert proc.wait(timeout=15) == 0
            checks += 1
        finally:
            if proc.poll() is None:
                proc.kill()

        # KEEL_GC_STRESS=1 soak (10 cycles)
        proc = subprocess.Popen([keel], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env({"KEEL_GC_STRESS": "1"}))
        try:
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["id"] == 1
            uri = "file:///gc_soak.keel"
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didOpen", "params": {"textDocument": {"uri": uri, "languageId": "keel", "version": 1, "text": "fn main() -> Int = 1\n"}}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["params"]["diagnostics"] == []
            for i in range(10):
                txt = f"fn main() -> Int = {i} + 1\n" if i % 3 else "fn main() -> Int = \"err\"\n"
                proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "textDocument/didChange", "params": {"textDocument": {"uri": uri, "version": i + 2}, "contentChanges": [{"text": txt}]}}))
                proc.stdin.flush()
                dn = lsp_read(proc.stdout)
                if i % 3:
                    assert dn["params"]["diagnostics"] == []
                else:
                    assert dn["params"]["diagnostics"][0]["code"] == "E_TYPE"
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "id": 99, "method": "shutdown", "params": {}}))
            proc.stdin.write(lsp_encode({"jsonrpc": "2.0", "method": "exit", "params": {}}))
            proc.stdin.flush()
            assert lsp_read(proc.stdout)["id"] == 99
            assert proc.wait(timeout=30) == 0
            checks += 1
        finally:
            if proc.poll() is None:
                proc.kill()
    return checks

def run_process(binary, args, env=None):
    return subprocess.run([str(binary), *args], env=env or make_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=60)

def suite_cli_and_formatting(binary):
    checks = 0
    v = run_process(binary, ["--version"])
    assert v.returncode == 0 and v.stdout.strip() == "keel-lsp 1.0.0", v.stderr
    checks += 1
    h = run_process(binary, ["--help"])
    assert h.returncode == 0 and "JSON-RPC" in h.stdout
    checks += 1
    bad = run_process(binary, ["--bogus"])
    assert bad.returncode != 0 and "unknown option" in bad.stderr
    checks += 1
    with tempfile.TemporaryDirectory(prefix="keel_lsp_fmt_") as tmp:
        formatter = pathlib.Path(tmp) / ("mock-fmt.cmd" if os.name == "nt" else "mock-fmt")
        if os.name == "nt":
            formatter.write_text("@echo off\r\npython -c \"import sys; print(sys.stdin.read().replace('  ', ' '), end='')\"\r\n", encoding="utf-8")
        else:
            formatter.write_text("#!/usr/bin/env python3\nimport sys\ns=sys.stdin.read()\nprint(s.replace('  ', ' '), end='')\n", encoding="utf-8")
            formatter.chmod(0o755)
        proc = subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env({"KEEL_FMT_BIN": str(formatter)}))
        uri = "file:///format.keel"
        try:
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})); proc.stdin.flush(); assert lsp_read(proc.stdout)["id"] == 1
            src = "fn main() -> Int =  1\n"
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{"uri":uri,"languageId":"keel","version":1,"text":src}}})); proc.stdin.flush(); lsp_read(proc.stdout)
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":2,"method":"textDocument/formatting","params":{"textDocument":{"uri":uri},"options":{}}})); proc.stdin.flush(); changed=lsp_read(proc.stdout)
            assert changed["result"][0]["newText"] == "fn main() -> Int = 1" + ("\r\n" if os.name == "nt" else "\n"); checks += 1
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","method":"textDocument/didChange","params":{"textDocument":{"uri":uri,"version":2},"contentChanges":[{"text":"fn main() -> Int = 1" + ("\r\n" if os.name == "nt" else "\n")}]}})); proc.stdin.flush(); lsp_read(proc.stdout)
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":3,"method":"textDocument/formatting","params":{"textDocument":{"uri":uri},"options":{}}})); proc.stdin.flush(); unchanged = lsp_read(proc.stdout)
            while unchanged.get("id") != 3: unchanged = lsp_read(proc.stdout)
            assert unchanged["result"] == []
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":4,"method":"shutdown","params":{}})); proc.stdin.write(lsp_encode({"jsonrpc":"2.0","method":"exit","params":{}})); proc.stdin.flush(); lsp_read(proc.stdout); proc.wait(timeout=15)
        finally:
            if proc.poll() is None: proc.kill()
        proc = subprocess.Popen([str(binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=make_env({"KEEL_FMT_BIN": str(pathlib.Path(tmp) / "missing")}))
        try:
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})); proc.stdin.flush(); lsp_read(proc.stdout)
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","method":"textDocument/didOpen","params":{"textDocument":{"uri":uri,"languageId":"keel","version":1,"text":"fn main() -> Int = 1\n"}}})); proc.stdin.flush(); lsp_read(proc.stdout)
            proc.stdin.write(lsp_encode({"jsonrpc":"2.0","id":2,"method":"textDocument/formatting","params":{"textDocument":{"uri":uri}}})); proc.stdin.flush(); err=lsp_read(proc.stdout)
            assert err["error"]["code"] == -32603 and "keel-fmt not found" in err["error"]["message"]; checks += 1
        finally: proc.kill()
    return checks

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--lsp", default=str(pathlib.Path("target/release/keel_lsp.exe")))
    args = parser.parse_args()
    binary = pathlib.Path(args.lsp)
    print(f"LSP soak checks: {suite_lsp_and_gc_soak(str(binary))}")
    print(f"CLI/formatting checks: {suite_cli_and_formatting(binary)}")
