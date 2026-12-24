import re, time, pathlib, json, urllib.request
from stellar_sdk import Keypair, Network, SorobanServer, TransactionBuilder, scval, Address, xdr

seed = re.search(r'seed_phrase = "([^"]+)"', pathlib.Path.home().joinpath('.config/stellar/identity/lunas-deployer.toml').read_text()).group(1)
merchant = Keypair.from_mnemonic_phrase(seed)
payer = Keypair.random()
agent = Keypair.random()
for k in (payer, agent):
    __import__('subprocess').run(['curl','-s','https://friendbot.stellar.org/?addr='+k.public_key],capture_output=True)
    print('funded', k.public_key)
pathlib.Path('demo-keys.json').write_text(json.dumps({'merchant': merchant.public_key, 'payer': payer.public_key, 'agent': agent.public_key}))
server = SorobanServer('https://soroban-testnet.stellar.org')
CONTRACT = 'CDHAP5JQNE6BFDW6YNP3BOBWKJYEGIYA5M4LGTTKI3A6EUMEQFCKH7NF'
TOKEN = 'CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC'
proof = []

def invoke(fn, args, signer):
    acct = server.load_account(signer.public_key)
    tx = TransactionBuilder(acct, Network.TESTNET_NETWORK_PASSPHRASE, base_fee=100000).set_timeout(300).append_invoke_contract_function_op(CONTRACT, fn, args).build()
    tx = server.prepare_transaction(tx)
    tx.sign(signer)
    resp = server.send_transaction(tx)
    for _ in range(30):
        time.sleep(2)
        got = server.get_transaction(resp.hash)
        if str(got.status).endswith('SUCCESS'):
            print(fn, resp.hash, 'SUCCESS')
            proof.append({'fn': fn, 'tx': resp.hash})
            return got
        if str(got.status).endswith('FAILED'):
            print(fn, resp.hash, 'FAILED')
            raise SystemExit(1)
    raise SystemExit('timeout ' + fn)

def A(k): return scval.to_address(Address(k.public_key))
got = invoke('create_invoice', [A(merchant), A(payer), A(agent), scval.to_address(Address(TOKEN)), scval.to_int128(10000000)], merchant)
meta = xdr.TransactionMeta.from_xdr(got.result_meta_xdr)
iid = meta.v4.soroban_meta.return_value.u64.uint64
print('invoice_id', iid)
invoke('fund_escrow', [scval.to_uint64(iid), A(payer)], payer)
invoke('attest_delivery', [scval.to_uint64(iid), A(agent)], agent)
invoke('release', [scval.to_uint64(iid), A(merchant)], merchant)
pathlib.Path('proof.json').write_text(json.dumps({'contract': CONTRACT, 'invoice_id': iid, 'txs': proof}, indent=2))
print(json.dumps(proof, indent=2))
