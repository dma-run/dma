"""Create keystores and sign type-2 transactions without exposing key material."""
import os
import secrets

from evm import cast

def make_wallet(directory, name):
    directory = directory.resolve()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = directory / name
    password_path = directory / (name + ".password")
    password = secrets.token_hex(24)
    fd = os.open(password_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(password + "\n")
    try:
        # The child receives the generation password in its environment, never in argv.
        generation_env = dict(os.environ, CAST_PASSWORD=password)
        cast("wallet", "new", directory, name, env=generation_env)
        key.chmod(0o600)
        return wallet_address(directory, name)
    except BaseException:
        password_path.unlink(missing_ok=True)
        key.unlink(missing_ok=True)
        raise


def wallet_address(directory, name):
    directory = directory.resolve()
    return cast("wallet", "address", "--keystore", directory / name, "--password-file", directory / (name + ".password"))


def sign(chain, tx, nonce, plan, keystore, password_file):
    wallet_args = ["--keystore", keystore.resolve(), "--password-file", password_file.resolve()]
    if cast("wallet", "address", *wallet_args).lower() != tx["from"].lower():
        raise RuntimeError("signer does not match sender")
    if tx.get("to"):
        args = [tx["to"]]
        if tx["data"] != "0x":
            args.append(tx["data"])
    else:
        args = ["--create", tx["data"]]
    result = cast("mktx", "--rpc-url", "http://127.0.0.1:1", "--chain", chain, "--nonce", nonce,
                  "--value", plan.value, "--gas-limit", plan.gas, "--gas-price", plan.max_fee,
                  "--priority-gas-price", 0, *wallet_args, *args)
    if not result.startswith("0x02"):
        raise RuntimeError("signer did not produce a type-2 transaction")
    return result


def _derive_key(password, params, kdf="scrypt"):
    from hashlib import pbkdf2_hmac, scrypt

    salt = bytes.fromhex(params["salt"])
    if kdf == "scrypt":
        result = scrypt(password, salt=salt, n=params["n"], r=params["r"], p=params["p"],
                        dklen=params["dklen"], maxmem=512 * 1024 * 1024)
    elif kdf == "pbkdf2" and params.get("prf") == "hmac-sha256":
        result = pbkdf2_hmac("sha256", password, salt, params["c"], params["dklen"])
    else:
        raise ValueError("unsupported keystore derivation")
    if len(result) != 32:
        raise ValueError("invalid derived key size")
    return result


def _cipher(key, iv):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    return Cipher(algorithms.AES(key[:16]), modes.CTR(iv))


class LocalSigner:
    """Load an encrypted keystore and sign without passing private material to a child process."""

    def __init__(self, path, password):
        from hashlib import sha256
        from hmac import compare_digest
        import json
        import stat

        from ethcrypto import G, N, address, keccak, mul

        if stat.S_IMODE(path.stat().st_mode) != 0o600 or not path.is_file():
            raise PermissionError("keystore must be a regular file with mode 0600")
        try:
            store = json.loads(path.read_bytes())
            encrypted = store.get("crypto") or store["Crypto"]
            if encrypted["cipher"] != "aes-128-ctr":
                raise ValueError("unsupported keystore cipher")
            key = _derive_key(password, encrypted["kdfparams"], encrypted["kdf"])
            ciphertext = bytes.fromhex(encrypted["ciphertext"])
            if not compare_digest(keccak(key[16:] + ciphertext).hex(), encrypted["mac"].lower()):
                raise ValueError("keystore authentication failed")
            decrypt = _cipher(key, bytes.fromhex(encrypted["cipherparams"]["iv"])).decryptor()
            material = decrypt.update(ciphertext) + decrypt.finalize()
            private = int.from_bytes(material, "big")
            if len(material) != 32 or not 0 < private < N:
                raise ValueError("invalid signing key")
            self._private = private
            self.address = address(mul(private, G))
            stored = store.get("address")
            # Foundry keystores omit the optional address; the MAC above already authenticated the key.
            if stored is not None and (not isinstance(stored, str)
                                       or stored.lower().removeprefix("0x") != self.address[2:]):
                raise ValueError("keystore address mismatch")
            self.journal_key = sha256(b"dma relay journal\0" + material).digest()
        except (ValueError, KeyError, TypeError) as exc:
            raise PermissionError("keystore could not be authenticated") from None

    @classmethod
    def from_fd(cls, path, fd):
        with os.fdopen(os.dup(fd), "rb") as stream:
            password = stream.read(1024)
        if not password or len(password) >= 1024:
            raise PermissionError("invalid password input")
        return cls(path, password.removesuffix(b"\n"))

    def sign(self, chain, tx, nonce, fees):
        from ethcrypto import sign_type2

        if tx["from"].lower() != self.address:
            raise RuntimeError("sender does not match the signer")
        target = bytes.fromhex(tx["to"][2:]) if tx.get("to") else b""
        data = bytes.fromhex(tx["data"][2:])
        fields = [chain, nonce, 0, fees.max_fee, fees.gas, target, fees.value, data, []]
        return sign_type2(self._private, fields)[0]


def create_local_keystore(path, password):
    import json
    from uuid import uuid4

    from ethcrypto import G, N, address, keccak, mul

    private = secrets.randbelow(N - 1) + 1
    account = address(mul(private, G))
    params = {"salt": secrets.token_hex(32), "n": 2**15, "p": 1, "r": 8, "dklen": 32}
    key = _derive_key(password, params)
    iv = secrets.token_bytes(16)
    encrypt = _cipher(key, iv).encryptor()
    ciphertext = encrypt.update(private.to_bytes(32, "big")) + encrypt.finalize()
    encrypted = {"cipher": "aes-128-ctr", "cipherparams": {"iv": iv.hex()}, "ciphertext": ciphertext.hex(),
                 "kdf": "scrypt", "kdfparams": params, "mac": keccak(key[16:] + ciphertext).hex()}
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump({"version": 3, "id": str(uuid4()), "address": account[2:], "crypto": encrypted}, stream)
    return account
