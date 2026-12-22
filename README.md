# Keel LSP

Standalone Language Server Protocol implementation for Keel 1.0.0. It is extracted from Keel compiler core and can run directly as `keel-lsp` over stdio JSON-RPC 2.0.

## Capabilities

- Workspace diagnostics
- Hover and definition
- Document symbols
- Completion
- Inlay hints
- Document formatting through `keel-fmt`

## Development

```powershell
$env:KEEL_STD_DIR = "D:\projects\keel-lang\std"
$env:KEEL_RUNTIME_DIR = "D:\projects\keel-lang\runtime\native"
D:\projects\keel-lang\target\bootstrap\keel.exe build --release
D:\projects\keel-lang\target\bootstrap\keel.exe test
python scripts/test_lsp.py --lsp target/release/keel_lsp.exe
```

The local manifest uses `keel_compiler = { path = "../keel-lang/compiler" }`. The release manifest will use Keel v1.2.0 from Git.

## Installation

```text
keel install --git https://github.com/keellang/keel-lsp --tag v1.0.0
```

Packages are also planned for Homebrew, Scoop, and AUR.

## VS Code

Use the `keellang/keel-vscode` extension. Configure its language server executable to `keel-lsp` when it is not discovered from PATH.

## License

MIT + NO CLAUDE License (MITNC-1.0, `LicenseRef-MITNC-1.0`) — see [LICENSE](LICENSE).
