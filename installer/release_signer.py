"""Verify signer dependencies, public test vector and native ABI without generating keys or signatures."""
from pathlib import Path
from release_payload import hashfile, need

LIGHTER = 'lighter/signers/lighter-signer-linux-amd64.so'
LIGHTER_HASH = 'e4f0355e499c8608db4eae26824b81105b0d6a9fb91374661e61c1b4c70cc72c'
# RFC 8032 section 7.1, test 1. Public key and an already published signature only.
PUB = bytes.fromhex('d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a')
SIG = bytes.fromhex('e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155'
                    '5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')


def verify_signer(pure):
    binary = pure / LIGHTER
    need(binary.resolve(strict=True) == binary and hashfile(binary) == LIGHTER_HASH, 'Lighter signer binary differs')
    from lighter.signer_client import get_signer
    from nacl.signing import VerifyKey
    import pysui_fastcrypto as fc
    from tradecore.venues import _sui_signer as sui
    need(sui._pfc is fc and callable(fc.decode_bech32) and callable(sui.SuiSigner.serialized_user_signature),
         'native Aftermath signer dependencies unavailable')
    need(VerifyKey(PUB).verify(b'', SIG) == b'', 'Ed25519 verifier unavailable')
    # Bind the vendor library and function declarations. Never call a signer or create a client.
    library = get_signer()
    need(Path(library._name) == binary and callable(library.SignCreateOrder), 'Lighter signer ABI differs')
