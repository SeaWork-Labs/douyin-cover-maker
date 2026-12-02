#!/usr/bin/env python3
"""Restore the bundled fictional example locally; standard library, no network."""
import argparse
import base64
import hashlib
import json
from pathlib import Path

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    assets=Path(__file__).resolve().parents[1]/'assets'
    spec=json.loads((assets/'case-manifest.json').read_text())['case']
    data=base64.b64decode((assets/'case-image.base64.txt').read_bytes(),validate=False)
    if len(data)!=spec['bytes'] or hashlib.sha256(data).hexdigest()!=spec['sha256']:
        raise ValueError('Bundled example failed integrity validation')
    output=args.output.expanduser().absolute()
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('xb') as file: file.write(data)
    print(json.dumps({'path':str(output),'sha256':spec['sha256'],'width':spec['width'],'height':spec['height'],'example':True,'notice':'虚构美食主题示例，非本次生成结果'},ensure_ascii=False))
if __name__=='__main__': main()
