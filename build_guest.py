from pathlib import Path
import subprocess,os,lzma,tempfile,hashlib,json,re
root=Path(__file__).resolve().parent
manifest=root/'guest/Cargo.toml'
cargo=['cargo','+1.99.0','rustc','--manifest-path',str(manifest),'--release','--target','wasm32-wasip1','--locked','--','-C','link-arg=-Map=guest.map']
def docs():
    src=next(Path.home().glob('.cargo/registry/src/*/rustpython-doc-0.6.0'))
    with tempfile.TemporaryDirectory() as d:
        script=Path(d)/'doc.rs'
        script.write_text((src/'build.rs').read_text().replace('xz::encode_all(text.as_bytes(), 9).expect("xz encode")','text.as_bytes()'))
        exe=Path(d)/'doc.exe'
        subprocess.run(['rustc','+1.99.0','--edition=2024',script,'-o',exe],check=True)
        subprocess.run([exe],cwd=src,env=dict(os.environ,OUT_DIR=d),check=True)
        for out in root.glob('guest/target/release/build/rustpython-doc-*/out'):
            (out/'docs.xz').write_bytes(lzma.compress((Path(d)/'docs.xz').read_bytes()))
            (out/'index.rs').write_bytes((Path(d)/'index.rs').read_bytes())
if __name__=='__main__':
    if subprocess.run(cargo).returncode:
        if not any(not (x/'index.rs').exists() for x in root.glob('guest/target/release/build/rustpython-doc-*/out')):
            raise SystemExit(1)
        docs()
        subprocess.run(cargo,check=True)
    (root/'pybox/guest.wasm').write_bytes((root/'guest/target/wasm32-wasip1/release/guest.wasm').read_bytes())

    # Derive immutable boundaries from the exact linked binary, never hardcode.
    layout = (root/'guest/guest.map').read_text(encoding='utf-8',errors='replace')
    match = re.search(r'(?m)^ *([0-9a-f]+) +[0-9a-f]+ +([0-9a-f]+) +\.rodata *$',layout)
    if not match:
        raise RuntimeError("missing linker read-only section")
    lo,size = (int(x,16) for x in match.groups())
    (root/'pybox/layout.json').write_text(json.dumps(dict(
        sha256=hashlib.sha256((root/'pybox/guest.wasm').read_bytes()).hexdigest(),
        start=lo,end=lo+size)))
    subprocess.run(['cargo' ,'+1.99.0','build','--manifest-path',str(root/'numeric/Cargo.toml'),
                    '--target','wasm32-unknown-unknown','--release','--locked'],check=True)
    (root/'pybox/numeric.wasm').write_bytes((root/'numeric/target/wasm32-unknown-unknown/release/numeric.wasm').read_bytes())
