#!/usr/bin/env python3
# Initialize the XMM7360 via RPC: bring SIM/radio online, configure APN and attach.
import os
import sys
import time
from os.path import abspath, dirname, join

sys.path.insert(0, dirname(abspath(__file__)))
import configargparse  # noqa: E402
import rpc  # noqa: E402

parser = configargparse.ArgumentParser(
    default_config_files=[
        '/etc/xmm7360',
        join(dirname(abspath(__file__)), '..', 'xmm7360.ini'),
    ],
)
parser.add_argument('-a', '--apn', required=True)
cfg, _unknown = parser.parse_known_args()

r = rpc.XMMRPC()
for cmd in (
    'UtaMsSmsInit',
    'UtaMsCbsInit',
    'UtaMsNetOpen',
    'UtaMsCallCsInit',
    'UtaMsCallPsInitialize',
    'UtaMsSsInit',
    'UtaMsSimOpenReq',
):
    r.execute(cmd)

rpc.do_fcc_unlock(r)
rpc.UtaModeSet(r, 1)

r.execute(
    'UtaMsCallPsAttachApnConfigReq',
    rpc.pack_UtaMsCallPsAttachApnConfigReq(cfg.apn),
    is_async=True,
)

attached = False
for attempt in range(1, 13):
    attach = r.execute(
        'UtaMsNetAttachReq',
        rpc.pack_UtaMsNetAttachReq(),
        is_async=True,
    )
    _, status = rpc.unpack('nn', attach['body'])
    if status != 0xffffffff:
        attached = True
        print("attach requested, status 0x%x" % status)
        break
    time.sleep(5)

if not attached:
    print("attach failed after retries", file=sys.stderr)
    sys.exit(1)
