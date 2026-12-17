"""Bundle two verified Linux candidates in a single offline installer."""
import base64
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST = ROOT / 'dist'
HEADER = r'''#!/bin/sh
set -eu
if [ "$(uname -s)" != Linux ]; then echo "This installer needs Linux." >&2; exit 1; fi
case "$(uname -m)" in
    x86_64|amd64) marker=AMD64; digest=@AMD64@ ;;
    aarch64|arm64) marker=ARM64; digest=@ARM64@ ;;
    *) echo "Supported processors are x86-64 and ARM64." >&2; exit 1 ;;
esac
for tool in sha256sum base64 sed mktemp; do
    command -v "$tool" >/dev/null || { echo "Missing $tool. Install GNU coreutils and sed." >&2; exit 1; }
done
dest="$HOME/.local/bin"
mkdir -p "$dest"
file="$dest/vespera-connector"
tmp=$(mktemp "$dest/.vespera-connector.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
sed -n "/^BEGIN_$marker\$/,/^END_$marker\$/{ /^BEGIN_/d; /^END_/d; p; }" "$0" | base64 -d >"$tmp"
actual=$(sha256sum <"$tmp")
if [ "${actual%% *}" != "$digest" ]; then
    echo "The connector checksum failed. Download a fresh installer." >&2
    exit 1
fi
chmod 700 "$tmp"
if ! "$tmp" --help >/dev/null; then
    echo "Cannot run this build. Check glibc compatibility and executable permissions." >&2
    exit 1
fi
if [ -e "$file" ] && [ ! -f "$file" ]; then echo "Unexpected install destination." >&2; exit 1; fi
mv -f "$tmp" "$file"
echo "Installed $file ($marker)." >&2
if [ "${1:-}" = --install-only ]; then exit 0; fi
exec "$file" linux-setup "$@"
exit 1
'''


def candidate(folder, architectures):
    manifest = json.loads((folder / 'SOURCE.json').read_text())
    data = (folder / 'vespera-connector').read_bytes()
    machine = int.from_bytes(data[18:20], 'little')
    if data[:6] != b'\x7fELF\x02\x01' or machine not in architectures or manifest.get('machine') not in architectures[machine]:
        raise ValueError(f'Wrong executable architecture in {folder}')
    if hashlib.sha256(data).hexdigest() != manifest['sha256']:
        raise ValueError(f'Changed candidate in {folder}')
    for name, digest in manifest['source_inputs'].items():
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError('Source changed since build: ' + name)
    return manifest, data


def main():
    x86, first = candidate(DIST / 'linux', {62: ('amd64', 'x86_64')})
    arm, second = candidate(DIST / 'linux-arm64', {183: ('arm64', 'aarch64')})
    if arm['source_inputs'] != x86['source_inputs']:
        raise ValueError('Candidates use different source inputs.')
    out = DIST / 'installer'
    out.mkdir(parents=True, exist_ok=True)
    installer = out / 'install-vespera.sh'
    header = HEADER.replace('@AMD64@', x86['sha256']).replace('@ARM64@', arm['sha256'])
    with installer.open('wb') as f:
        f.write(header.encode())
        for marker, data in [(b'AMD64', first), (b'ARM64', second)]:
            f.write(b'BEGIN_' + marker + b'\n' + base64.encodebytes(data) + b'END_' + marker + b'\n')
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()
    (out / 'SHA256SUMS').write_text(f'{digest}  {installer.name}\n', newline='\n')
    (out / 'SOURCE.json').write_text(json.dumps(dict(artifact=installer.name, sha256=digest,
        builder_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        amd64=x86['sha256'], arm64=arm['sha256'], signed=False), indent=2) + '\n')
    print(installer, digest)


if __name__ == '__main__':
    main()
