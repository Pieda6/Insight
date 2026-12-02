#!/usr/bin/env bash
# usage: localbuild.sh <context-dir> <tag>   (local-only proxy shim; shipped Dockerfile untouched)
set -euo pipefail
ctx=$1; tag=$2; S=${S:-$(pwd)}
tmp=$(mktemp -d -p $S); cp -r "$ctx"/. "$tmp"/; cp /root/.ccr/ca-bundle.crt "$tmp"/zz-ccr-ca.crt
P=${HTTPS_PROXY:-$https_proxy}
python3 - "$tmp/Dockerfile" "$P" <<'PY'
import sys,re
p,proxy=sys.argv[1],sys.argv[2]; lines=open(p).read().splitlines(); out=[]
for l in lines:
    out.append(l)
    if l.startswith("FROM "):
        out += ["COPY zz-ccr-ca.crt /zz-ccr-ca.crt",
                f"ENV HTTPS_PROXY={proxy} https_proxy={proxy} PIP_CERT=/zz-ccr-ca.crt",
                "RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && echo 'Acquire::https::CAInfo \"/zz-ccr-ca.crt\";' > /etc/apt/apt.conf.d/99ca"]
out += ["ENV HTTPS_PROXY= https_proxy= PIP_CERT="]
open(p,"w").write("\n".join(out)+"\n")
PY
docker build --network host -q -t "$tag" "$tmp"
rm -rf "$tmp"
