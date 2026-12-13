#!/usr/bin/env python3
"""Verify Elysium creation input and runtime against local Foundry artifacts."""
import argparse
import json
from pathlib import Path
import re
import sys

from deploy import CONSTRUCTORS, NAMES, ZERO, address, deployed_code
from evm import OUT, cast, create, digest, require, template_runtime
from rpc import CHAIN_ID, Rpc

CONTRACTS = (*NAMES, 'Port')
CLONE_PREFIX = '363d3d373d3d3d363d73'
CLONE_SUFFIX = '5af43d82803e903d91602b57fd5bf3'


def require_hash(value):
    require(isinstance(value, str) and re.fullmatch(r'0x[0-9a-f]{64}', value), 'invalid transaction hash')
    return value


def read_record(path):
    record = json.loads(path.read_bytes())
    keys = {'chainId', 'deployer', 'addresses', 'block', 'transactions', 'constructorArgs', 'runtimeSha256'}
    require(isinstance(record, dict) and record.keys() == keys, 'invalid deployment record fields')
    require(record['chainId'] == CHAIN_ID and type(record['block']) is int and record['block'] > 0,
            'invalid deployment chain or block')
    for key in ('addresses', 'constructorArgs', 'runtimeSha256'):
        require(record[key].keys() == set(CONTRACTS), f'invalid {key} fields')
    require(record['transactions'].keys() == set(NAMES), 'invalid deployment transaction labels')
    deployer = address(record['deployer'])
    addrs = {name: address(value) for name, value in record['addresses'].items()}
    require(len(set(addrs.values())) == len(CONTRACTS), 'duplicate deployment addresses')
    args = record['constructorArgs']
    usdc, pool, zero, threshold = args['PortFactory']
    address(usdc)
    address(pool)
    require(zero == ZERO and isinstance(threshold, str) and re.fullmatch(r'0|[1-9][0-9]{0,77}', threshold)
            and int(threshold) < 2**256, 'invalid factory constructor arguments')
    factory = addrs['PortFactory']
    require(args['PortRegistry'] == args['PortLens'] == [factory] and args['Port'] == [factory, usdc, pool],
            'constructor bindings differ')
    require(create(factory, 1) == addrs['Port'], 'implementation address differs from factory CREATE')
    for name in NAMES:
        tx = record['transactions'][name]
        require(tx.keys() == {'hash', 'block', 'gasUsed'} and type(tx['block']) is int and type(tx['gasUsed']) is int
                and 0 < tx['block'] <= record['block'] and tx['gasUsed'] > 0, 'invalid deployment transaction record')
        require_hash(tx['hash'])
    require(max(tx['block'] for tx in record['transactions'].values()) == record['block'], 'deployment block differs')
    require(all(re.fullmatch(r'[0-9a-f]{64}', v) for v in record['runtimeSha256'].values()), 'invalid runtime hash')
    return record, deployer, addrs


def getter(rpc, target, signature):
    result = rpc.call('eth_call', {'to': target, 'data': cast('sig', signature)}, 'latest')
    require(isinstance(result, str) and re.fullmatch(r'0x0{24}[0-9a-fA-F]{40}', result), f'{signature}: invalid reply')
    return '0x'+result[-40:].lower()


def verify(path, rpc, artifacts, port=None):
    record, deployer, addrs = read_record(path)
    require(rpc.number('eth_chainId') == CHAIN_ID, 'RPC chain differs')
    args = record['constructorArgs']
    built = {name: json.loads((artifacts/f'{name}.sol'/f'{name}.json').read_bytes()) for name in CONTRACTS}
    factory = addrs['PortFactory']
    impl = getter(rpc, factory, 'portImpl()')
    require(impl == addrs['Port'], 'factory implementation differs')
    usdc, pool, _, threshold = args['PortFactory']
    immutables = {
        'PortFactory': {'usdc': usdc, 'poolManager': pool, 'portImpl': impl, 'latchThreshold': int(threshold)},
        'Port': {'factory': factory, 'usdc': usdc, 'poolManager': pool},
        'PortRegistry': {'portFactory': factory}, 'PortLens': {'factory': factory},
    }
    init_sizes = {}
    runtime_sizes = {}
    for name in NAMES:
        entry = record['transactions'][name]
        tx = rpc.call('eth_getTransactionByHash', entry['hash'])
        receipt = rpc.call('eth_getTransactionReceipt', entry['hash'])
        require(isinstance(tx, dict) and isinstance(receipt, dict), f'{name}: missing transaction or receipt')
        require(tx['hash'].lower() == receipt['transactionHash'].lower() == entry['hash'] and tx['to'] is None
                and tx['from'].lower() == deployer and int(tx['value'], 16) == 0
                and receipt['status'] == '0x1' and receipt['contractAddress'].lower() == addrs[name]
                and create(deployer, int(tx['nonce'], 16)) == addrs[name]
                and int(receipt['blockNumber'], 16) == int(tx['blockNumber'], 16) == entry['block']
                and int(receipt['gasUsed'], 16) == entry['gasUsed'] and tx['blockHash'] == receipt['blockHash'],
                f'{name}: creation transaction or receipt differs')
        code = built[name]['bytecode']['object'] + cast('abi-encode', CONSTRUCTORS[name], *args[name])[2:]
        require(tx['input'].lower() == code.lower(), f'{name}: creation input differs')
        init_sizes[name] = (len(code)-2)//2
    for name in CONTRACTS:
        code = template_runtime(name, immutables[name], built[name])
        require(deployed_code(rpc, addrs[name]) == code, f'{name}: runtime byte differs')
        require(digest(code) == record['runtimeSha256'][name], f'{name}: recorded runtime hash differs')
        runtime_sizes[name] = (len(code)-2)//2
    token = getter(rpc, factory, 'token()')
    setter = getter(rpc, factory, 'tokenSetter()')
    require(setter == (deployer if token == ZERO else ZERO), 'token setter does not match link state')
    if port:
        code = '0x'+CLONE_PREFIX+impl[2:]+CLONE_SUFFIX
        require(deployed_code(rpc, address(port)) == code, 'Port clone: runtime byte differs')
    lines = [f'PASS Elysium {CHAIN_ID} deployment bytes',
             f'token() {token}  tokenSetter() {setter}']
    for name in CONTRACTS:
        init = f"{init_sizes[name]} creation bytes, " if name in init_sizes else ''
        lines.append(f'{name} {init}{runtime_sizes[name]} runtime bytes; immutables {", ".join(immutables[name])}')
    if port:
        lines.append('Port clone 45 runtime bytes')
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', type=Path, required=True)
    parser.add_argument('--rpc-url', required=True)
    parser.add_argument('--port')
    parser.add_argument('--artifacts', type=Path, default=OUT)
    args = parser.parse_args()
    try:
        print(verify(args.deployment, Rpc(args.rpc_url), args.artifacts, args.port))
    except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
        print(f'FAIL {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
