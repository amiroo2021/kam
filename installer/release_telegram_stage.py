"""Build a sealed serving tree in its original canonical package layout. Keep the upstream tree unchanged. No path spoofing or late import substitution. Called only from the product's offline guest stage."""
import os,sys,shutil,tempfile,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1];dest=ROOT.parent;sys.path.insert(0,str(ROOT/'installer'))
from release_payload import need,hashfile

def main():
 need(Path(sys.prefix)==dest/'product' and sys.flags.isolated and ROOT==dest/'source' and Path('/proc/1/comm').read_text().strip()=='systemd','private stage interpreter required');from adapter_wiring import apply_adapter_wiring,verify_adapter_wiring
 raw=dest/'gateway';served=dest/'gateway-serving';rel=Path('plugins/platforms/telegram/adapter.py');spec=json.loads((ROOT/'installer/release-lock/gateway.json').read_bytes());need(hashfile(raw/rel)==spec['members'][rel.as_posix()],'unbound gateway adapter');shutil.copytree(raw,served)
 with tempfile.TemporaryDirectory(dir=dest) as t:
  d=Path(t);r=d/'root';f=r/rel;f.parent.mkdir(parents=True);shutil.copyfile(raw/rel,f);home=d/'profile';home.mkdir();(home/'config.yaml').write_text('{}\n');result=apply_adapter_wiring(hermes_root=r,hermes_home=home,capabilities=['trade']);need(result['ok'] and verify_adapter_wiring(hermes_root=r,capabilities=['trade'])[0],'adapter wiring failed');(served/rel).write_bytes(f.read_bytes())
 need(verify_adapter_wiring(hermes_root=served,capabilities=['trade'])[0] and set(spec['members'])=={p.relative_to(served).as_posix() for p in served.rglob('*') if p.is_file()},'unmeasured gateway serving file');need(all(hashfile(served/n)==h for n,h in spec['members'].items() if n!=rel.as_posix()),'non-adapter gateway file changed');sys.path.insert(0,str(served));import tui_gateway.server,tui_gateway.methods_groups;print('sealed gateway layout; room worker imports available')
if __name__=='__main__':main()
