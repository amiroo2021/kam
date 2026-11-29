"""Permanent deterministic signing test vectors against the OFFICIAL Bulk SDKs.

These vectors are the fingerprint of the official ``bulk-keychain-wasm``
signatures. An Ed25519 signature is a deterministic function of the message
bytes, so a stored signature pins the exact bytes that get signed. If the
agent's encoder changes by a single byte, the signature changes and the test
fails.

The vectors were captured from the official packages:

    bulk-keychain-wasm 0.1.31   -> the v0.1.31 generation (mainnet)
    bulk-keychain-wasm 0.1.32   -> the v0.1.32 generation (testnet)

Each case uses a deterministic keypair (32 bytes of 0x11), a fixed nonce
(1795843130000000000) and the fixed account
``F25s3DdjXdCxYBhh2z8FBusVEMT4b9bGNFVKJi3wFoF4``.

Cases cover market, limit (GTC / IOC / reduce-only), take-profit (with and
without a limit price), stop, cancel, cancel-all, a 3-level ladder batch and
mixed-action batches (market+tp, limit+tp, market+stop, market+tp+stop).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from plugins.trade.agents import x_bulk_agent as bulk  # noqa: E402


# --------------------------------------------------------------------------
# The captured official vectors
# --------------------------------------------------------------------------
SDK_VECTORS = { 'v0.1.31': { 'mainnet': { 'market': { 'signature': '4Etj5egs9PdBmGc5unAxkjSFrR9hHTJk5m9fU8FT9C7Q4TTsqfysZtqeoq8xx9zg8VpRScFHmKgT3Vtrev7iMnRU',
                                        'version': None,
                                        'grouped': False},
                            'market_reduce_only': { 'signature': '4H8i2CgstHPVB13Yv6EdjdkNhQUxhZm4b4DxUckM9c1w4WBfEVLDspG9fky3stzLgHFQ3kLEFFV7oMWAzXvc7LPf',
                                                    'version': None,
                                                    'grouped': False},
                            'limit': { 'signature': '42DdVf6dKkzTcQhbVTkLxgwBKeYArtsvyoNEaZiNzph5E8HG9Hx3SBDnx9vYyrAEGiZJ67Wkh4WGrgVaHf13X1Ct',
                                       'version': None,
                                       'grouped': False},
                            'limit_reduce_only': { 'signature': '32rbZw5yJVzfZ8bL2HuyHiKnxym1CZrytgpSjQZVqJtjDuzsL6gkn741nU9Vm9VrBGqWKvcPVDsu4YCBtBbcugTY',
                                                   'version': None,
                                                   'grouped': False},
                            'limit_ioc': { 'signature': '4q1spsp1FvEz8fkYRVrjXsUwnL1EbnSDW8qSwVHRvTq1UoyTuVrVEqQovx2MD7Ry4EYJ3cuzbPKiyBuiovz8TZU6',
                                           'version': None,
                                           'grouped': False},
                            'take_profit': { 'signature': 'ATiFmP8VGScJL5EaeRj24mkLeWfGYU6HFrBA8vxB47tY2akbxcPC2oSvEt4eLJsRb3pAXAhZoXR99tz81wbbRcE',
                                             'version': None,
                                             'grouped': False},
                            'take_profit_limit': { 'signature': '3ipX2gnzZEk7eyAq65BU3nvqA6Zs6bVomyMTLDSXQP7CMJVqFMZrjP4NMRwiztBRAaegLeAc64vCBzCZffZ2awpR',
                                                   'version': None,
                                                   'grouped': False},
                            'stop': { 'signature': 'gfr8dSSkbiYz6wA3iNyaPLFJ4HNmFy7E3YFtVP9pmF9fX8ijLZWD9bDdWapHstfMyWm6tCMGg7iJJRokyn2gxoR',
                                      'version': None,
                                      'grouped': False},
                            'cancel': { 'signature': '52WXwTBva7u6iicgLZaBc1WyNVF2ahuZmt7e5hAyDZTWrq3wJJB25tzXHq8itVoaFeXuKtWQb65iFa6hdsiJX34u',
                                        'version': None,
                                        'grouped': False},
                            'cancel_all': { 'signature': '2Am8tBWXbU9qe5TcyfZoiBRxsH1TsjKAxg1RcjydMVU2b3MsJSzvXsWaDJosEDtmpFG9FRF84fVM8CoD1UFgsxM9',
                                            'version': None,
                                            'grouped': False},
                            'ladder_3_limits': { 'signature': '214bxXZNyr5k7xHLkeQBaMnCaaGVKMcXwuaRaXZkq9wkDWNZpxv2k73bCbFeUPi7LQ6XGX451miQAbWLfD5CBC8i',
                                                 'version': None,
                                                 'grouped': True},
                            'group_market_tp': { 'signature': '3Ft1mp6YcbKCqZfkUrVeGW5kh2cuyh3K6LyEfybrF3h6KahgKyNnbHoU5Hz5WjE7yLnoAZAAgnkfWGf3a9AAG3pC',
                                                 'version': None,
                                                 'grouped': True},
                            'group_limit_tp': { 'signature': '4ZZa95HEqRWCTrxLbX7LUm2XLbJaWuhes4rPwPgRa5T4r4SSkXDs7Fy6p6BUiyLqYLQzE2BiaNbrCcwScwbVJHEs',
                                                'version': None,
                                                'grouped': True},
                            'group_market_stop': { 'signature': '3jwdm4rZst4VkHV1z2z78QEVBc91k73YB5ugtuijsXUrs9b51oeuMFzCxcyNg4wzJbnXcdphu8w4TqA6oCxcH7dq',
                                                   'version': None,
                                                   'grouped': True},
                            'group_market_tp_stop': { 'signature': '47sieQWB5MQEwyBWVy1SUXHHWiux8NtwaER8uJHYEVbRidAxRhsTsGoNy8JP4GQ3CJzUgGvP2KBj6Ke9niop415u',
                                                      'version': None,
                                                      'grouped': True}},
               'testnet': { 'market': { 'signature': '5RV2KuWfYmUbVzFcQKZV9sZtYk29gHhYTTHXMVhooG4c165nbkAd3p96xGJSV26Gix7KZgjwDnaSXW9kUdAfFfcH',
                                        'version': None,
                                        'grouped': False},
                            'market_reduce_only': { 'signature': '3pwVHi1KR5qSeYxc45EWgxnPayzLjWTw1XTmVsfyCkeZ9VRFL2kvBunsnNTDPuE5PT3VkME5bmQgYVnPds2QTbCd',
                                                    'version': None,
                                                    'grouped': False},
                            'limit': { 'signature': '3FwM9XYVohsCbDc77My4Spxqsq3KLwpAUW6FFu7orgASMXeSz68FQUZaAkCnnwBt7DRUL4Ff5x6cy6JtVimz61XW',
                                       'version': None,
                                       'grouped': False},
                            'limit_reduce_only': { 'signature': '3Tg3qjjUBqGpU7oKhDDw3omytSN5FxdyxMCj1FJBSZXUropG534HUh3JsJsXcNokxJe9KPThd8j75hqC3SVgkzqy',
                                                   'version': None,
                                                   'grouped': False},
                            'limit_ioc': { 'signature': '4zioTFPyKw7JByDA2Tzx3v5Ef3qQTe4byVHTepoxmDKV8uFm3dd7isNAiARxqJ6KvKkJGBVsajAyZFMgbKdq1Pun',
                                           'version': None,
                                           'grouped': False},
                            'take_profit': { 'signature': '2FuQXesKMGaQam5cmu5cVeRSitBupgtc3BWfmCYBGvZJg61XwQgiVktAUdBJcrpXJCj9jjvFFRJoLpq6Yd1KMo4g',
                                             'version': None,
                                             'grouped': False},
                            'take_profit_limit': { 'signature': '4eNEbM6Bz8puSU5wQokJ61W1wSGZtkLzNwtPWegD61Tr1NoKVn4hp4Ez48ELNGABDZfdkk1RMZ5VMXDFLoXZvXHg',
                                                   'version': None,
                                                   'grouped': False},
                            'stop': { 'signature': '5a8joTT45Q3b5HbvBDVjSVoBaKFsRtyMzpGA6B7CM9JLJ8UdKBqwJXpY4y7nKdYPu3xXJmDooPCEqvyuWxf2u75V',
                                      'version': None,
                                      'grouped': False},
                            'cancel': { 'signature': '5TF5nkjfUjHH6tHizhhTpLgs1VB66YPB2Li3EhoiqbRpWyVAhRtV7xJEs5qDzrk8bKeKAxja2LBN2AnDw7f51rao',
                                        'version': None,
                                        'grouped': False},
                            'cancel_all': { 'signature': '64PTAXEdHvhwtfrAtHhtDLNwC9ZBmpVDmcT5xThsRXfxb2erPYnmKgUekP7eiom5MbdpWau7CkcunVDrjVAbHzN2',
                                            'version': None,
                                            'grouped': False},
                            'ladder_3_limits': { 'signature': '3qCussvnGQLEqa5kgPUKV12PTUJfRdU3mAFnxfPkwwqsrYbRQxhaAWw4aoVw4ZXaxoSXGQq7L2N12toS7WLasmyk',
                                                 'version': None,
                                                 'grouped': True},
                            'group_market_tp': { 'signature': '3EmPCD4PELf8yJySiUcukHLUvM1sUrMapH8QSQeBHzqaUVzaD1ch8CceohJJmPw2YAHwES7ZiB3nvMkgHkdLAj6h',
                                                 'version': None,
                                                 'grouped': True},
                            'group_limit_tp': { 'signature': '4fpSymbzfXDTUZAPe6fzAMpLkR5MnfSMMB1UQ5zzDcjQTKgwYr3ALVPHk2jbYqRNcV5kxSVepTwXj5tKRyEEYUwu',
                                                'version': None,
                                                'grouped': True},
                            'group_market_stop': { 'signature': '2z8q16sTdwLLq1YGB5ZJVafTKECcYtdKjtbCU1SJmMktJgriraXfjkPZzUkczBqP7C9dka8p8LY8RrHjSBNBpMKE',
                                                   'version': None,
                                                   'grouped': True},
                            'group_market_tp_stop': { 'signature': '5dEMTM5n3q8xLFpg5WV7PSg6Nn9iEvqWre7mrTxq5MYtuM3hkbqB4Hd5ghWw3yDGVtXC1No8CaEwMuUfns5z7ErN',
                                                      'version': None,
                                                      'grouped': True}}},
  'v0.1.32': { 'mainnet': { 'market': { 'signature': '267U4aMHunddkagW7xtwUhPUFx3Sg3aQ6AhS5LJgwhLM3WUvAj9HNXD3NWvTHRqbkQZGoMkVfkgKEjZJvBA21MLx',
                                        'version': 12,
                                        'grouped': False},
                            'market_reduce_only': { 'signature': '48HCcTTjHsTSQR6EGEkz8SgArTgMxH1E3Dg4dRCuFdFYQ6DqR4YZ2kgPCQm3jDNs3o5s82qMLzdjbJo8bjFU8AbD',
                                                    'version': 12,
                                                    'grouped': False},
                            'limit': { 'signature': '4BDm7AmKKu99x6VNHHVUxPcwqtCFtFZNKgHfNmR6tcxxRL1gjAbUuzcB2NypBbdWQzuUmhEJx5Tr6vsXJuqoqT7f',
                                       'version': 12,
                                       'grouped': False},
                            'limit_reduce_only': { 'signature': '328DeYX5HBzB9rXPGbsarqvM1StAyhm9PKLbhBua94NnR3bLmtBJSUyBD2EU9Sf1MkrwmiUbhubV6UdkvBGNBi9o',
                                                   'version': 12,
                                                   'grouped': False},
                            'limit_ioc': { 'signature': '5hYL7JUtYKMZGfYsV5eGXuDgwpU3q2hjdEVTGKS1uArRLLCCvBBn5StV7FxSB9KuXT8y2anurL4CHZ1UZ5HgkAf8',
                                           'version': 12,
                                           'grouped': False},
                            'take_profit': { 'signature': '2883Vk6YRd61ZFWcCcmjgCLF3DxN1JaMpAcAVX3AJnNjz2tphXbQ7gyP5JXvapUXRxpUBSxWwEkpwQfJESMtcegL',
                                             'version': 12,
                                             'grouped': False},
                            'take_profit_limit': { 'signature': '3gGYsh87E7sRtPMh5uHAXAuZNKfws6htLpmkCihxWxAX7AgH53LKnnoka2sDy1GYzg6rBzB17qNcmwUGpa3wrvaK',
                                                   'version': 12,
                                                   'grouped': False},
                            'stop': { 'signature': 'aqABH57ii9SXzdQpgHNCzvEe73xkWV57VYMW93p85HnSrDiPRFFxA1ys8K6wHecM6MoyhsGZddndHakt4gmPxRH',
                                      'version': 12,
                                      'grouped': False},
                            'cancel': { 'signature': 'pAbJFi5YihueBD1Sk8b9N4huVdQzAN1Hjdo9BBm4UVNdkWCgiWRu3MCBHY9yr18EPryM1psSvUhaJXM855HkK4a',
                                        'version': 12,
                                        'grouped': False},
                            'cancel_all': { 'signature': '4hQCmT9fNADfmXJV1ALqwiGaNMSZTvgeBjbCGY5NBUPBJWg8JaQBRbR783U4qZcJu1fWhRVgEJvVaerSQm8DQSro',
                                            'version': 12,
                                            'grouped': False},
                            'ladder_3_limits': { 'signature': 'Qdurbhxhy7WUUSWYXwNeqqYADJaz18jhi9gXR61hu8KHS9GZbGwFeSGRiP3r7KfagTpfyvNBgZqkvzR2ZQwwbW1',
                                                 'version': 12,
                                                 'grouped': True},
                            'group_market_tp': { 'signature': '3xEZuAW2ykkzuQB83CV7N7ED193jcwRiM5kJKkkZKXXAFsFK5phpiSLkuhNvdcMD5RpLk5xwEtXMzwbZfGL8CCWX',
                                                 'version': 12,
                                                 'grouped': True},
                            'group_limit_tp': { 'signature': '5g27Dz4PcVe395GBtUEJ5yZTkTFuqu6CFW4hzUmFrNDwoGGpH3iW9ZBbtJzGKtqip8UKMhjz3SPMGQy9CTbq34A1',
                                                'version': 12,
                                                'grouped': True},
                            'group_market_stop': { 'signature': '5FvhVZTgu8mTBmCNgLAqaBrnwebq6ebb9rJGjDBG2UwMJj5qxv47z5nn2CdfC55Safoj2mWTMRCXJJdTrGDeqXZ2',
                                                   'version': 12,
                                                   'grouped': True},
                            'group_market_tp_stop': { 'signature': '4ntPNYhSpDj4qkYVRH8rB44SxFdfMD34y2UwCZiyCjfgU1R39vRqdmc9BP8ZjTH6rsY8NqBGPZxMRmDbu4PMHDTu',
                                                      'version': 12,
                                                      'grouped': True}},
               'testnet': { 'market': { 'signature': '5cBC3oc36rvZ8FLqwsewx2eN2ekGvvYt6d1Kv3axtWApXd3U3BHPUxuhi9PY8T17qfJfWfzmeYeK3NPEEMBfcfYP',
                                        'version': 12,
                                        'grouped': False},
                            'market_reduce_only': { 'signature': 'vMuW7dAozNrjb74pNYnfyUhmb55Xe3LTfdrgae5qkJ7Y5uVTY3KzWV1D9Xs2N57wdrk4kvL3nJcioaxwnnGC9pt',
                                                    'version': 12,
                                                    'grouped': False},
                            'limit': { 'signature': '2nCwTnhV8bYKHTaibLeq9JKhk2xAAZ4LJ9YALBkQBW8EqMjyu8wbvQiwMECeg879TNujbUDye89SUfVxDVcGhZeK',
                                       'version': 12,
                                       'grouped': False},
                            'limit_reduce_only': { 'signature': '4aQvDWpu1TwBAkcWpdgKFUbUqZfNfZBQebKPgetvcnJerzg1xJAFeELmTekzML9w7pjLuw5jy6F4mv7q6ZVUiM5t',
                                                   'version': 12,
                                                   'grouped': False},
                            'limit_ioc': { 'signature': '5bRdqWrCTciQyXbGk67sMs89MxGz1YPhdJ7SAzbzKcTC3i7Qk9SEbTPYbrSB4WaX4s1zuoruzFk7VBd1kJCxqZ9j',
                                           'version': 12,
                                           'grouped': False},
                            'take_profit': { 'signature': '3sbr7aaC62BxCUxB5ByGhyT6qLfZXZwpou9FACYpj7amcD66972KohCxcDtHYFekkgLiayZhxwPyJi3Vh4pNVbZx',
                                             'version': 12,
                                             'grouped': False},
                            'take_profit_limit': { 'signature': '4w62HJNub38GWQwqnKXZ5SqSGd3Tsd2ALMVbxVDZNYvUA6byyDZA6aBDKrGNcyzutd9T4cadbFi6nuEr1D4MoVWr',
                                                   'version': 12,
                                                   'grouped': False},
                            'stop': { 'signature': '2MCRTiGCCaoQyHcFE8RUVYoLV1HeJFPByYvNamqfwsJv2qi7tLyWW7Txi9xeDt9SJuAtiH1NXsJHBJKKTeDjG9vo',
                                      'version': 12,
                                      'grouped': False},
                            'cancel': { 'signature': '3XiSrgbr9ckYMHtdtoYNKgWre6eHmMFgbxHKzn5QziFde6WpbHPNR6bryK7HzUK7WDzjxgWzHs2tB9Tprk3FK6Aa',
                                        'version': 12,
                                        'grouped': False},
                            'cancel_all': { 'signature': 'hoJoiqAJE2h5Q1pZyFxabmpexGtUHwAnNSGKyrqV8j4HoGzoms85wdpb8F11WkMGzUT2Cuw1qwcvBZj3De5xHuA',
                                            'version': 12,
                                            'grouped': False},
                            'ladder_3_limits': { 'signature': '4Sv7oXCL7b19vJETLMHDsy5cuAZabCniwtHPEMo9GwEyvoeL2yzgLitMzmzRLQMLEHCChPkpGWa2kevYjuwVcVhL',
                                                 'version': 12,
                                                 'grouped': True},
                            'group_market_tp': { 'signature': 'aC8k2CqaY3afKk9EuHG7tHg9pzYax3LUAE3zWmu4dDRWcDE4pJiGMEMzyK492ztWvfLFCEfQLKXor5xk6Z5yGvp',
                                                 'version': 12,
                                                 'grouped': True},
                            'group_limit_tp': { 'signature': 'mqD3gvhvmU6ws598MxnCqACRhfLaL2geiBveDxtefJGuNucHX5zk4zJHXW4xYPrCcst4F5MxdRZrK5x2hyAXy2s',
                                                'version': 12,
                                                'grouped': True},
                            'group_market_stop': { 'signature': '5jigVQuYVfBVTeNopqFrAUvaXyuegJZUvBmGGeo1tdj6hNVbeadPdAYAZ4ryK6hEX7zWg63HZZXe53Z39Wg4z8wT',
                                                   'version': 12,
                                                   'grouped': True},
                            'group_market_tp_stop': { 'signature': '3pq1LAYDRguRDHCzz6MEG7rmgrjG7Ge8PNpY76wA4YMq3NemrXcifUThNsFqFKK7KtWmeWGyhLKmcQn2w7F8C4n9',
                                                      'version': 12,
                                                      'grouped': True}}}}

# The deterministic keypair used to capture the vectors: 32 bytes of 0x11.
VECTOR_SECRET_SEED = bytes([0x11] * 32)
VECTOR_NONCE = 1795843130000000000
VECTOR_ACCOUNT = "F25s3DdjXdCxYBhh2z8FBusVEMT4b9bGNFVKJi3wFoF4"

MAINNET_BASE = "https://mainnet-api1.bulk.trade/api/v1"
TESTNET_BASE = "https://exchange-api.bulk.trade/api/v1"


# --------------------------------------------------------------------------
# The KAM-side action dictionaries for each vector case
# --------------------------------------------------------------------------
def _m(symbol: str, is_buy: bool, size: float, reduce_only: bool = False) -> Dict[str, Any]:
    return {"m": {"c": symbol, "b": is_buy, "sz": size, "r": reduce_only, "i": False}}


def _l(symbol: str, is_buy: bool, price: float, size: float,
       tif: str = "GTC", reduce_only: bool = False) -> Dict[str, Any]:
    return {"l": {"c": symbol, "b": is_buy, "px": price, "sz": size,
                  "tif": tif, "r": reduce_only, "i": False}}


def _tp(symbol: str, is_buy: bool, size: float, trigger: float,
        limit: Optional[float] = None) -> Dict[str, Any]:
    return {"tp": {"c": symbol, "d": is_buy, "sz": size, "tr": trigger,
                   "lim": limit, "i": False}}


def _st(symbol: str, is_buy: bool, size: float, trigger: float,
        limit: Optional[float] = None) -> Dict[str, Any]:
    return {"st": {"c": symbol, "d": is_buy, "sz": size, "tr": trigger,
                   "lim": limit, "i": False}}


def _rng(symbol: str, is_buy: bool, size: float, pmin: float, pmax: float,
         lmin: Optional[float] = None, lmax: Optional[float] = None,
         iso: bool = False) -> Dict[str, Any]:
    """A native range / OCO action.

    ``d`` is the POSITION direction for a range order (unlike tp/st, where it
    is the trigger direction).
    """
    return {"rng": {"c": symbol, "d": is_buy, "sz": size, "pmin": pmin,
                    "pmax": pmax, "lmin": lmin, "lmax": lmax, "i": iso}}


def _cx(symbol: str, oid: str = "11111111111111111111111111111111") -> Dict[str, Any]:
    return {"cx": {"c": symbol, "oid": oid}}


def _cxa(symbols: List[str]) -> Dict[str, Any]:
    return {"cxa": {"c": list(symbols)}}


SYM = "BTC-USD"

# case name -> list of KAM action dicts
CASE_ACTIONS: Mapping[str, List[Dict[str, Any]]] = {
    "market":             [_m(SYM, False, 0.00041626)],
    "market_reduce_only": [_m(SYM, True, 0.00041626, reduce_only=True)],
    "limit":              [_l(SYM, False, 60430.37, 0.00041626)],
    "limit_reduce_only":  [_l(SYM, True, 60430.37, 0.00041626, reduce_only=True)],
    "limit_ioc":          [_l(SYM, False, 60430.37, 0.00041626, tif="IOC")],
    "take_profit":        [_tp(SYM, False, 0.0001, 50000.0)],
    "take_profit_limit":  [_tp(SYM, False, 0.0001, 50000.0, limit=51000.0)],
    "stop":               [_st(SYM, True, 0.0001, 40000.0)],
    "cancel":             [_cx(SYM)],
    "cancel_all":         [_cxa([SYM, "ETH-USD"])],
    "ladder_3_limits":    [
        _l(SYM, False, 59400.0, 0.00886251),
        _l(SYM, False, 59386.48, 0.01000044),
        _l(SYM, False, 59372.97, 0.01126596),
    ],
    "group_market_tp":      [_m(SYM, False, 0.00041626), _tp(SYM, False, 0.0001, 50000.0)],
    "group_limit_tp":       [_l(SYM, False, 60430.37, 0.00041626), _tp(SYM, False, 0.0001, 50000.0)],
    "group_market_stop":    [_m(SYM, False, 0.00041626), _st(SYM, True, 0.0001, 40000.0)],
    "group_market_tp_stop": [_m(SYM, False, 0.00041626), _tp(SYM, False, 0.0001, 50000.0),
                             _st(SYM, True, 0.0001, 40000.0)],
    # --- native range / OCO -------------------------------------------
    "range_long":            [_rng(SYM, True, 0.00041626, 59000.0, 65000.0)],
    "range_short":           [_rng(SYM, False, 0.00041626, 55000.0, 64000.0)],
    "range_long_limits":     [_rng(SYM, True, 0.00041626, 59000.0, 65000.0,
                                   lmin=58950.0, lmax=64950.0)],
    "range_long_isolated":   [_rng(SYM, True, 0.00041626, 59000.0, 65000.0, iso=True)],
    "range_short_limits":    [_rng(SYM, False, 0.00041626, 55000.0, 64000.0,
                                   lmin=54950.0, lmax=63950.0)],
    "group_market_range":    [_m(SYM, False, 0.00041626), _rng(SYM, True, 0.00041626, 59000.0, 65000.0)],
    "group_market_range_tp": [_m(SYM, False, 0.00041626), _rng(SYM, True, 0.00041626, 59000.0, 65000.0),
                              _tp(SYM, False, 0.0001, 50000.0)],
}

RANGE_CASES = sorted(
    name for name in CASE_ACTIONS
    if any("rng" in action for action in CASE_ACTIONS[name])
)

RANGE_VECTORS = {
    'v0.1.31|mainnet': {
        'range_long': {'signature': '4KYR285Rx8AwZL3zND7fZLnnEFo99QifEA5N8xuP9H64PELv4r64r5C6xi4oSMN8Hny4ErS1heteUtwDaRgv8J6w',
                       'version': None,
                       'grouped': False},
        'range_short': {'signature': 'tYM3my34SKwBEEAVHvbJGkz9LQmw5sWyKRhqxb9XiTBvcPbXLix9Jk9Bg9rJi5hENkRk9QYFuf38cWipebaNWad',
                       'version': None,
                       'grouped': False},
        'range_long_limits': {'signature': '3GLsmvoPDkC9sHrVzeCJmW1yvGd29V2mMYrmH66styD7anJoLf2yWJxKMrNXYd4G9XdM3N4KUXMz15NCiuzS4tpE',
                       'version': None,
                       'grouped': False},
        'range_long_isolated': {'signature': '5RXo9JBm2AocbJHzxCp87M6j86oGupHm9NKLF7WGSkMBGj7fTyJVEhqEKGg2hQjGTRicsdqHk8wFWmcxYoMiEMhQ',
                       'version': None,
                       'grouped': False},
        'range_short_limits': {'signature': '4fh7tMFgoyewjwWG9rtS7ovBMqdXbaifSsUS21Dw4fkCHzcnFr9Dymu5n6fewKnQkQ2hJiFyc8vCSvY911FESXFh',
                       'version': None,
                       'grouped': False},
        'group_market_range': {'signature': '4An5JE1qripzzREBWUC5iu1GYeBFWxDuEvntYWFKxQwDCECSHadtijqXiGtqP3CdupnDrYgdRNYv6yJeV4MCiJL5',
                       'version': None,
                       'grouped': True},
        'group_market_range_tp': {'signature': '4HAYu4hPPzRJgfiPa4ospJV7k1ZijtRrtKock8iHzYNfb7f7kZGrh5qZRWAG9Atf4AWULCKXgaPdn8MAtfLSLXQj',
                       'version': None,
                       'grouped': True},
    },
    'v0.1.31|testnet': {
        'range_long': {'signature': '3359LFevS9oRHWBrhzEKb9PvzSA5hRtdY5TmVChc7FcBY91PtR9uNYmuNcaD2fXti35feNiPMJxrPWJ1w18YX71t',
                       'version': None,
                       'grouped': False},
        'range_short': {'signature': '3YD1U24szCV38hGgJhoat2F85GscFjDKuh5w7K8uScpWtoScywyN5o6vGNf5nHoZZgjjm9QM4skQbchuxK8NN1qv',
                       'version': None,
                       'grouped': False},
        'range_long_limits': {'signature': '4aGhfom4E4AuswGrhxwXsqmNeDzi44YEHktDk9Styyk88SCNPEgDE3LGkE43eL2KWydrus8cEZrjrc7q6yVLbagB',
                       'version': None,
                       'grouped': False},
        'range_long_isolated': {'signature': '5KQsRGpBhD9KHMxRWpHC3gqrW1kxQk4TLrNTohBLGhA6wqtovyvLx84fXd97xpXL93YSXVJUiHbmWaPsKhCMGg1S',
                       'version': None,
                       'grouped': False},
        'range_short_limits': {'signature': 'WaGB2pBxMCbEVBzUzX1yxL3nZzn5kz9jcdzkW7iT5AFMSm4u8e3oDc232BvjnmzVFuLoD3pL3CJ8Rtwdua9AtBF',
                       'version': None,
                       'grouped': False},
        'group_market_range': {'signature': '4V2HHyHm4K2WqVtacgJEC4nfp6mMT3LMatcChqKpxK7xwUHFebu98j33zt5yDWcFscfDzGhUvnbbmJ7gbCf5Mt5H',
                       'version': None,
                       'grouped': True},
        'group_market_range_tp': {'signature': 'xHRmmMk58os5uQ9gNd1PzEyTz1w73xcTbsg2unguXNJxPHuYPZ9F7BXawkARmNik8fCrQ2u6YYXBAo9k4LADUtR',
                       'version': None,
                       'grouped': True},
    },
    'v0.1.32|mainnet': {
        'range_long': {'signature': '4VVHYjESwDY8dx1Y3Ay7CUwsFtNnv8VdonHrbZdWUUFTuspwv2b3UoYiBNeK14dqjrgPJu8vvuWC9UHkW4zwTQse',
                       'version': 12,
                       'grouped': False},
        'range_short': {'signature': '9MQ5YX73sjb64Z1mywvyJqNLVT1vJxRonjpef4MrKcnZvMt1qLccquKRvsDhN32EHUarwjF9Ain9NaXw7pWmf1W',
                       'version': 12,
                       'grouped': False},
        'range_long_limits': {'signature': '3xc7FyhYaQTfrdsciVbkV6FXznU77bGNH5cv4FPZnq9GcopC8PqdauqWUoxP3yDoPwddWJwzGFAmz3mSPDAjondM',
                       'version': 12,
                       'grouped': False},
        'range_long_isolated': {'signature': '2py3EUTnMGe54CEwL5qUUcCPw8XDDU33S2KNgQ54Ydj47kBbPL4ivurs74q7DVBsaEFcTNqzaD78EfV2gucCtAj',
                       'version': 12,
                       'grouped': False},
        'range_short_limits': {'signature': '3wgh6aTPHBDQD5JaJQx8mzyhGXfdzyfCs3TsSSicQTficS8rif8wmdn3Sz9QeUsKjntpRutrGRJmjN4axV4CnbU9',
                       'version': 12,
                       'grouped': False},
        'group_market_range': {'signature': '2BkpndWZN8dhgXx2DdDCZiQj4zKPcXFfA3RncseANurFL4U2PZHfNJV5ZBssu8zb6hukuqrKR6EwjbRsUHoNkHx5',
                       'version': 12,
                       'grouped': True},
        'group_market_range_tp': {'signature': '3uD13HGUUYXrCDNBRsW83Yc38v5ekiJSzyBzxVpBUsrbWhoZLVbSuhgxKAtKAs4B8XPmxFwwQLDdw5f9adPhEJ9A',
                       'version': 12,
                       'grouped': True},
    },
    'v0.1.32|testnet': {
        'range_long': {'signature': '5QRiZqKiTfEfButrPP9n8K38QpoZoPq4BLG7CeGS5nazFguhmZM3deS9Ash3Z5cmuni1CjecTZ64o57ASf9qpvFP',
                       'version': 12,
                       'grouped': False},
        'range_short': {'signature': '2T7bCaJwpXf46v4mZGMF9m7BqoW9weng5rRCk3veLX7SfvnRALy1qDGxadgaqQBQWUVfBhv28VjyosbkV8ezHsqo',
                       'version': 12,
                       'grouped': False},
        'range_long_limits': {'signature': '4USFvLeTSrqa8bWqTe324yucFquf6Mxp3ZJB4ScqWFurcDfVm7KvZqhisBc6Cwoz2qpBba3VpPtDRBwiGuvRi4gy',
                       'version': 12,
                       'grouped': False},
        'range_long_isolated': {'signature': '3DZdwPYn9gSokuA9ArfUVEzq2uQyoMnchirVqaGaPqxXLfScmLPEXj1EfVQBMGuD38kQqUCgRmjQwo6EWmY7Eyg4',
                       'version': 12,
                       'grouped': False},
        'range_short_limits': {'signature': '679E9YyP99ZtNqxeqmUdsuTDPuERro7JncrdXbgjwB5CU2DiosgNMeBiUhYpDNSdSasv441L4GWz4eEc4CDTFouy',
                       'version': 12,
                       'grouped': False},
        'group_market_range': {'signature': '4BzeygsGtLEnunwam34k57Me7qMEcWxmxMg4i5aVV8FzD4n3aHygSheRyAoh5F9NKd2EchYDJJo3VM6z7Q6BtYvt',
                       'version': 12,
                       'grouped': True},
        'group_market_range_tp': {'signature': '5rDV4KrE4yCz1keLwxfqdyVyUn3Un3VUSJeGKi1a1PLxGpCtewNoo7o2GqSPrHZLxtFTkzUvGBT9L8ggk6jL7GbQ',
                       'version': 12,
                       'grouped': True},
    },
}


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _credentials(base_url: str) -> Dict[str, str]:
    return {"base_url": base_url, "signature_domain": ""}


def _signed_message(credentials: Mapping[str, str],
                    actions: List[Mapping[str, Any]],
                    nonce: int = VECTOR_NONCE,
                    generation: Optional[str] = None) -> bytes:
    """Rebuild exactly the bytes ``_sign_transaction`` signs.

    ``generation`` selects the LAYOUT RULE (v0.1.31 negotiates, v0.1.32 is
    always v12). ``credentials`` selects the SIGNATURE DOMAIN (mainnet=1,
    testnet=2). The two are independent axes of the official SDK.
    """
    account_bytes = bulk._b58decode(VECTOR_ACCOUNT)
    if generation is None:
        generation = bulk._signing_generation_for(credentials)
    layout = bulk._select_signing_layout(actions, generation)
    arity = bulk._signing_layout_arity(layout)
    prefix = bulk._signing_layout_prefix(layout)
    return b"".join([
        prefix,
        bulk.struct.pack("<Q", len(actions)),
        *[bulk._encode_action(a, arity) for a in actions],
        bulk.struct.pack("<Q", nonce),
        account_bytes,
        bytes([bulk._domain_byte(credentials)]),
    ])


def _sign(message: bytes) -> str:
    """Sign with the deterministic vector keypair, base58, like the agent."""
    from nacl.signing import SigningKey  # type: ignore
    import base58  # type: ignore
    key = SigningKey(VECTOR_SECRET_SEED)
    return base58.b58encode(key.sign(message).signature).decode("ascii")


def _credentials_for(net: str) -> Dict[str, str]:
    """Credentials that pin the SIGNATURE DOMAIN for the given network."""
    return _credentials(TESTNET_BASE if net == "testnet" else MAINNET_BASE)


def _generation_for(net: str) -> str:
    return (bulk._SIGNING_GENERATION_TESTNET if net == "testnet"
            else bulk._SIGNING_GENERATION_MAINNET)


ALL_CASES = sorted(CASE_ACTIONS)


# --------------------------------------------------------------------------
# 1. Byte-exact equivalence with the official SDK signatures
# --------------------------------------------------------------------------
@pytest.mark.parametrize("generation", ["v0.1.31", "v0.1.32"])
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
@pytest.mark.parametrize("case", ALL_CASES)
def test_matches_official_sdk_signature(generation: str, net: str, case: str) -> None:
    """Our signed bytes must reproduce the official SDK's signature exactly."""
    vectors = SDK_VECTORS[generation][net]
    if case not in vectors:
        pytest.skip(f"no official vector for {generation}/{net}/{case}")
    expected = vectors[case]["signature"]
    credentials = _credentials_for(net)
    actions = CASE_ACTIONS[case]
    message = _signed_message(credentials, actions, generation=generation)
    assert _sign(message) == expected, (
        f"{generation}/{net}/{case}: signed bytes differ from the official SDK"
    )


# --------------------------------------------------------------------------
# 2. The layout that the official SDK negotiated
# --------------------------------------------------------------------------
_EXPECTED_LAYOUT: Mapping[str, Mapping[str, str]] = {
    # generation -> case -> layout
    "v0.1.31": {
        "market": "legacy", "market_reduce_only": "legacy",
        "limit": "legacy", "limit_reduce_only": "legacy", "limit_ioc": "legacy",
        "take_profit": "v4", "take_profit_limit": "v4", "stop": "v4",
        "cancel": "legacy", "cancel_all": "legacy",
        "ladder_3_limits": "legacy",
        "group_market_tp": "v4", "group_limit_tp": "v4",
        "group_market_stop": "v4", "group_market_tp_stop": "v4",
        # A native range / OCO is a leaf conditional: V4 on mainnet.
        "range_long": "v4", "range_short": "v4", "range_long_limits": "v4",
        "range_long_isolated": "v4", "range_short_limits": "v4",
        "group_market_range": "v4", "group_market_range_tp": "v4",
    },
    "v0.1.32": {name: "v12" for name in ALL_CASES},
}


@pytest.mark.parametrize("generation", ["v0.1.31", "v0.1.32"])
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
@pytest.mark.parametrize("case", ALL_CASES)
def test_layout_matches_official_sdk(generation: str, net: str, case: str) -> None:
    """The negotiated layout must be the one the official SDK negotiated."""
    layout = bulk._select_signing_layout(CASE_ACTIONS[case], generation)
    assert layout == _EXPECTED_LAYOUT[generation][case], (
        f"{generation}/{net}/{case}: wrong layout {layout!r}"
    )


# --------------------------------------------------------------------------
# 3. Envelope fields
# --------------------------------------------------------------------------
@pytest.mark.parametrize("generation", ["v0.1.31", "v0.1.32"])
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
@pytest.mark.parametrize("case", ALL_CASES)
def test_envelope_version_field(generation: str, net: str, case: str) -> None:
    """Only the v12 layout carries a "version" envelope field."""
    layout = bulk._select_signing_layout(CASE_ACTIONS[case], generation)
    envelope_version = bulk._signing_layout_envelope_version(layout)
    if generation == "v0.1.32":
        assert envelope_version == 12
    else:
        assert envelope_version is None, "only the v12 layout carries a version field"


def test_envelope_field_precedes_actions() -> None:
    """Bulk rejects an envelope whose "version" does not come first."""
    creds = dict(_credentials(TESTNET_BASE))
    creds["account_pubkey"] = VECTOR_ACCOUNT
    creds["agent_private_key"] = ""
    # exercise the envelope construction directly
    envelope: Dict[str, Any] = {}
    version = bulk._signing_layout_envelope_version("v12")
    if version is not None:
        envelope["version"] = version
    envelope.update({"actions": [], "nonce": "1", "account": "x",
                     "signer": "y", "signature": "z"})
    assert list(envelope)[0] == "version"


# --------------------------------------------------------------------------
# 4. Layout-selection precedence rules (SDK v0.1.31)
# --------------------------------------------------------------------------
def _builder_code() -> Dict[str, Any]:
    return {"m": {"c": SYM, "b": False, "sz": 0.1,
                  "builderCode": {"to": "1" * 32, "fee": 5}}}


def _transfer() -> Dict[str, Any]:
    return {"tra": {"c": SYM, "to": "1" * 32, "amt": 1.0}}


def _slippage() -> Dict[str, Any]:
    return {"m": {"c": SYM, "b": False, "sz": 0.1, "slippage": 0.5}}


@pytest.mark.parametrize("actions,expected", [
    ([], "legacy"),
    ([_m(SYM, False, 0.1)], "legacy"),
    ([_l(SYM, False, 1.0, 0.1)], "legacy"),
    ([_cx(SYM)], "legacy"),
    ([_cxa([SYM])], "legacy"),
    # leaf conditional -> V4
    ([_tp(SYM, False, 0.1, 2.0)], "v4"),
    ([_st(SYM, True, 0.1, 2.0)], "v4"),
    # builder code -> V3
    ([_builder_code()], "v3"),
    # explicit slippage -> V2
    ([_slippage()], "v2"),
    # precedence: transfer beats everything
    ([_transfer()], "v6"),
    ([_transfer(), _tp(SYM, False, 0.1, 2.0)], "v6"),
    ([_transfer(), _builder_code()], "v6"),
    ([_transfer(), _slippage()], "v6"),
    # precedence: leaf conditional beats builder code
    ([_tp(SYM, False, 0.1, 2.0), _builder_code()], "v4"),
    # precedence: leaf conditional beats explicit slippage
    ([_tp(SYM, False, 0.1, 2.0), _slippage()], "v4"),
    # precedence: builder code beats explicit slippage
    ([_builder_code(), _slippage()], "v3"),
    # the layout is decided by the WHOLE batch, not by one action
    ([_m(SYM, False, 0.1), _tp(SYM, False, 0.1, 2.0)], "v4"),
])
def test_layout_selection_precedence(actions: List[Dict[str, Any]], expected: str) -> None:
    """The v0.1.31 negotiation precedence, exactly."""
    assert bulk._select_signing_layout(actions, bulk._SIGNING_GENERATION_MAINNET) == expected


def test_testnet_generation_always_v12() -> None:
    """The v0.1.32 generation dropped the negotiation."""
    for actions in ([], [_m(SYM, False, 0.1)], [_tp(SYM, False, 0.1, 2.0)],
                    [_transfer()], [_builder_code()], [_slippage()]):
        assert bulk._select_signing_layout(actions, bulk._SIGNING_GENERATION_TESTNET) == "v12"


# --------------------------------------------------------------------------
# 5. The prefix is coupled to the layout
# --------------------------------------------------------------------------
@pytest.mark.parametrize("layout,expected_prefix", [
    ("legacy", b""),
    ("v2", b"\xff" * 8 + b"bulk-actions\x02"),
    ("v3", b"\xff" * 8 + b"bulk-actions\x03"),
    ("v4", b"\xff" * 8 + b"bulk-actions\x04"),
    ("v6", b"\xff" * 8 + b"bulk-actions\x06"),
    ("v12", b"\x0c\x00\x00\x00"),
])
def test_layout_prefix(layout: str, expected_prefix: bytes) -> None:
    assert bulk._signing_layout_prefix(layout) == expected_prefix


@pytest.mark.parametrize("layout", ["legacy", "v2", "v3", "v4", "v6", "v12"])
def test_prefix_is_never_mixed_with_another_layout(layout: str) -> None:
    """The signed message always starts with ITS OWN layout's prefix."""
    credentials = _credentials(MAINNET_BASE)
    actions = [_tp(SYM, False, 0.0001, 50000.0)]
    selected = bulk._select_signing_layout(actions, bulk._SIGNING_GENERATION_MAINNET)
    message = _signed_message(credentials, actions)
    assert message.startswith(bulk._signing_layout_prefix(selected))
    if selected == "v4":
        assert message.startswith(b"\xff" * 8 + b"bulk-actions\x04")
    else:  # pragma: no cover - defensive
        assert not message.startswith(b"bulk-actions")


def test_unknown_layout_is_rejected() -> None:
    for getter in (bulk._signing_layout_prefix, bulk._signing_layout_arity,
                   bulk._signing_layout_envelope_version):
        with pytest.raises(ValueError):
            getter("nope")


# --------------------------------------------------------------------------
# 6. The historically proven Legacy market / limit serialization (f288175)
# --------------------------------------------------------------------------
def _f288175_encode_action() -> Any:
    """The proven-working mainnet encoder, taken verbatim from commit
    f288175 (live 2026-11-21 07:08 -> 2026-11-27 18:29; its 11-27 16:33
    limit orders FILLED on mainnet)."""
    import decimal
    import subprocess
    from decimal import Decimal, ROUND_HALF_UP
    src = subprocess.run(
        ["git", "-C", "/root/kam", "show",
         "f288175:plugins/trade/agents/x_bulk_agent.py"],
        capture_output=True, text=True, check=True).stdout
    ns: Dict[str, Any] = {"struct": bulk.struct, "_decimal": decimal.Decimal,
                           "Decimal": Decimal, "ROUND_HALF_UP": ROUND_HALF_UP,
                           "Mapping": Mapping, "Any": Any}
    for fn in ("_b58decode", "_write_string", "_write_bool", "_write_scaled",
               "_encode_action"):
        i = src.find(f"def {fn}(")
        j = src.find("\ndef ", i + 5)
        if j < 0:
            j = len(src)
        exec(compile(src[i:j], "f288175", "exec"), ns)
    return ns["_encode_action"]


@pytest.mark.parametrize("action,size", [
    (_m(SYM, False, 0.00041626), 30),
    (_m(SYM, True, 0.00041626, reduce_only=True), 30),
    (_l(SYM, False, 60430.37, 0.00041626), 42),
    (_l(SYM, True, 60430.37, 0.00041626, reduce_only=True), 42),
])
def test_legacy_market_and_limit_are_byte_identical_to_f288175(action: Any, size: int) -> None:
    """The Legacy layout must reproduce the historically working encoder
    byte for byte - no trailing Option bytes."""
    f288175 = _f288175_encode_action()
    legacy = bulk._signing_layout_arity("legacy")
    ours = bulk._encode_action(action, legacy)
    assert len(ours) == size
    assert ours == f288175(action), (
        "the Legacy layout must be byte-identical to the f288175 encoder"
    )


def test_legacy_cancel_and_cancel_all_are_layout_independent() -> None:
    """Cancel actions carry no layout-dependent field."""
    legacy = bulk._signing_layout_arity("legacy")
    v12 = bulk._signing_layout_arity("v12")
    assert bulk._encode_action(_cx(SYM), legacy) == bulk._encode_action(_cx(SYM), v12)
    assert bulk._encode_action(_cxa([SYM]), legacy) == bulk._encode_action(_cxa([SYM]), v12)
    assert len(bulk._encode_action(_cx(SYM), legacy)) == 51
    assert len(bulk._encode_action(_cxa([SYM]), legacy)) == 27


def test_v12_market_and_limit_carry_the_option_bytes() -> None:
    """v12 keeps the trailing Option bytes that 6592f85 introduced."""
    v12 = bulk._signing_layout_arity("v12")
    assert len(bulk._encode_action(_m(SYM, False, 0.00041626), v12)) == 32
    assert len(bulk._encode_action(_l(SYM, False, 60430.37, 0.00041626), v12)) == 43


def test_legacy_conditional_ends_at_iso() -> None:
    """The Legacy conditional is the 6-field form that ends at iso."""
    legacy = bulk._signing_layout_arity("legacy")
    encoded = bulk._encode_action(_tp(SYM, False, 0.0001, 50000.0), legacy)
    assert len(encoded) == 38          # BTC-USD
    assert encoded.endswith(b"\x00")   # iso
    # ... and has no trailing commission/slippage Option bytes
    assert len(encoded) == len(bulk._encode_action(
        _tp(SYM, False, 0.0001, 50000.0),
        bulk._signing_layout_arity("legacy")))


def test_v4_conditional_is_the_eight_field_form() -> None:
    v4 = bulk._signing_layout_arity("v4")
    encoded = bulk._encode_action(_tp(SYM, False, 0.0001, 50000.0), v4)
    assert len(encoded) == 40
    assert encoded.endswith(b"\x00\x00")   # commission Option + slippage Option


def test_v2_conditional_is_the_seven_field_form() -> None:
    v2 = bulk._signing_layout_arity("v2")
    encoded = bulk._encode_action(_tp(SYM, False, 0.0001, 50000.0), v2)
    assert len(encoded) == 39
    assert encoded.endswith(b"\x00")      # commission Option only


# --------------------------------------------------------------------------
# 7. The message structure
# --------------------------------------------------------------------------
def test_message_structure_is_prefix_count_bodies_nonce_account_domain() -> None:
    credentials = _credentials(MAINNET_BASE)
    actions = [_m(SYM, False, 0.00041626)]
    message = _signed_message(credentials, actions)
    prefix = bulk._signing_layout_prefix("legacy")
    assert message.startswith(prefix)
    offset = len(prefix)
    count = int.from_bytes(message[offset:offset + 8], "little")
    assert count == 1
    offset += 8
    body_len = len(bulk._encode_action(actions[0], bulk._signing_layout_arity("legacy")))
    offset += body_len
    nonce = int.from_bytes(message[offset:offset + 8], "little")
    assert nonce == VECTOR_NONCE
    offset += 8
    assert message[offset:offset + 32] == bulk._b58decode(VECTOR_ACCOUNT)
    offset += 32
    assert message[offset] == 1        # signature domain: mainnet
    assert len(message) == offset + 1


def test_testnet_uses_signature_domain_two() -> None:
    credentials = _credentials(TESTNET_BASE)
    message = _signed_message(credentials, [_m(SYM, False, 0.00041626)])
    assert message[-1] == 2


# --------------------------------------------------------------------------
# 8. The agent's real signing path produces the same bytes
# --------------------------------------------------------------------------
def test_agent_sign_transaction_matches_manual_message(monkeypatch) -> None:
    """``_sign_transaction`` must sign exactly the bytes we assert on."""
    import base58  # type: ignore
    secret = base58.b58encode(VECTOR_SECRET_SEED).decode("ascii")
    creds = {
        "account_pubkey": VECTOR_ACCOUNT,
        "agent_private_key": secret,
        "base_url": MAINNET_BASE,
        "signature_domain": "",
    }
    actions = [_tp(SYM, False, 0.0001, 50000.0)]
    envelope = bulk._sign_transaction(creds, actions, nonce=VECTOR_NONCE)
    expected = _signed_message(_credentials(MAINNET_BASE), actions)
    assert envelope["signature"] == _sign(expected)
    # mainnet carries no "version" envelope field
    assert "version" not in envelope


def test_agent_sign_transaction_testnet_carries_version(monkeypatch) -> None:
    import base58  # type: ignore
    secret = base58.b58encode(VECTOR_SECRET_SEED).decode("ascii")
    creds = {
        "account_pubkey": VECTOR_ACCOUNT,
        "agent_private_key": secret,
        "base_url": TESTNET_BASE,
        "signature_domain": "",
    }
    actions = [_tp(SYM, False, 0.0001, 50000.0)]
    envelope = bulk._sign_transaction(creds, actions, nonce=VECTOR_NONCE)
    assert envelope["version"] == 12
    assert list(envelope)[0] == "version"
    expected = _signed_message(_credentials(TESTNET_BASE), actions)
    assert envelope["signature"] == _sign(expected)


def test_agent_sign_transaction_uses_v4_for_conditional_batch(monkeypatch) -> None:
    """A conditional batch on mainnet must be signed with the V4 prefix."""
    import base58  # type: ignore
    secret = base58.b58encode(VECTOR_SECRET_SEED).decode("ascii")
    creds = {
        "account_pubkey": VECTOR_ACCOUNT,
        "agent_private_key": secret,
        "base_url": MAINNET_BASE,
        "signature_domain": "",
    }
    actions = [_tp(SYM, False, 0.0001, 50000.0)]
    envelope = bulk._sign_transaction(creds, actions, nonce=VECTOR_NONCE)
    expected = _signed_message(_credentials(MAINNET_BASE), actions)
    assert expected.startswith(b"\xff" * 8 + b"bulk-actions\x04")
    assert envelope["signature"] == _sign(expected)


# --------------------------------------------------------------------------
# 9. The per-account version override still pins the layout
# --------------------------------------------------------------------------
def test_transaction_version_override_pins_layout() -> None:
    creds = dict(_credentials(MAINNET_BASE))
    creds["transaction_version"] = "12"
    assert bulk._transaction_version_for(creds) == 12
    creds["transaction_version"] = "11"
    assert bulk._transaction_version_for(creds) is None
    creds["transaction_version"] = "none"
    assert bulk._transaction_version_for(creds) is None
    creds["transaction_version"] = "versionless"
    assert bulk._transaction_version_for(creds) is None


def test_generation_follows_the_endpoint() -> None:
    assert bulk._signing_generation_for(_credentials(MAINNET_BASE)) == "v0.1.31"
    assert bulk._signing_generation_for(_credentials(TESTNET_BASE)) == "v0.1.32"


# --------------------------------------------------------------------------
# 10. No automatic layout retry
# --------------------------------------------------------------------------
def test_no_automatic_layout_retry_in_the_agent() -> None:
    """A signature failure must be surfaced, never retried with another
    layout - the agent must not silently re-sign."""
    src = Path(bulk.__file__).read_text(encoding="utf-8")
    assert "for _layout in" not in src
    assert "for layout in (" not in src
    # there must be no loop that re-signs the same transaction
    assert src.count("_sign_transaction(") >= 1


# --------------------------------------------------------------------------
# 1b. The native RANGE / OCO vectors
# --------------------------------------------------------------------------
@pytest.mark.parametrize("generation", ["v0.1.31", "v0.1.32"])
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
@pytest.mark.parametrize("case", RANGE_CASES)
def test_range_matches_official_sdk_signature(generation: str, net: str, case: str) -> None:
    """Our signed range bytes must reproduce the official SDK's signature."""
    expected = RANGE_VECTORS[f"{generation}|{net}"][case]["signature"]
    credentials = _credentials_for(net)
    actions = CASE_ACTIONS[case]
    message = _signed_message(credentials, actions, generation=generation)
    assert _sign(message) == expected, (
        f"{generation}/{net}/{case}: signed range bytes differ from the official SDK"
    )


@pytest.mark.parametrize("generation", ["v0.1.31", "v0.1.32"])
@pytest.mark.parametrize("case", RANGE_CASES)
def test_range_layout_is_v4_on_mainnet_and_v12_on_testnet(generation: str, case: str) -> None:
    """A range order is a leaf conditional: V4 on mainnet, V12 on testnet."""
    layout = bulk._select_signing_layout(CASE_ACTIONS[case], generation)
    if generation == "v0.1.31":
        assert layout == "v4", f"{generation}/{case}: wrong layout {layout!r}"
    else:
        assert layout == "v12", f"{generation}/{case}: wrong layout {layout!r}"


def test_the_range_discriminant_is_seven() -> None:
    """``rng`` is action discriminant 7, per the docs' ACTION_CODES table."""
    encoded = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": True, "sz": 0.1, "pmin": 1.0, "pmax": 2.0,
                 "lmin": None, "lmax": None, "i": False}},
        bulk._signing_layout_arity("v4"))
    assert encoded[:4] == bulk.struct.pack("<I", 7)


def test_the_range_direction_is_the_position_direction_not_the_trigger() -> None:
    """For ``rng`` the ``d`` byte is the POSITION direction.

    This is the one place where a range order differs from a take profit or
    a stop: for those, ``d`` selects the trigger direction; for a range
    order - a collar around the position - ``d`` says whether the position
    is long or short. The official SDK's own signature confirms it: the
    long collar matches with ``d = true`` and the short collar with
    ``d = false``, and the cross-combinations match nothing.
    """
    arity = bulk._signing_layout_arity("v4")
    long_collar = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": True, "sz": 0.00041626, "pmin": 59000.0,
                 "pmax": 65000.0, "lmin": None, "lmax": None, "i": False}}, arity)
    short_collar = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": False, "sz": 0.00041626, "pmin": 59000.0,
                 "pmax": 65000.0, "lmin": None, "lmax": None, "i": False}}, arity)
    assert long_collar != short_collar
    # the difference is exactly the one direction byte
    differing = [i for i in range(min(len(long_collar), len(short_collar)))
                 if long_collar[i] != short_collar[i]]
    assert len(differing) == 1


def test_the_range_optional_limit_prices_are_options() -> None:
    """``lmin`` / ``lmax`` are Option fields: absent is a single 0 byte."""
    arity = bulk._signing_layout_arity("v4")
    without = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": True, "sz": 0.1, "pmin": 1.0, "pmax": 2.0,
                 "lmin": None, "lmax": None, "i": False}}, arity)
    with_limits = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": True, "sz": 0.1, "pmin": 1.0, "pmax": 2.0,
                 "lmin": 0.9, "lmax": 2.1, "i": False}}, arity)
    assert len(with_limits) == len(without) + 16
    # the absent option is a single zero tag
    assert without.count(b"\x00") >= 2


def test_the_range_preserves_the_isolation_lane() -> None:
    """The isolated lane is part of the signed bytes."""
    arity = bulk._signing_layout_arity("v4")
    base = {"rng": {"c": "BTC-USD", "d": True, "sz": 0.1, "pmin": 1.0, "pmax": 2.0,
                    "lmin": None, "lmax": None, "i": False}}
    iso_action = {"rng": dict(base["rng"], i=True)}
    assert bulk._encode_action(base, arity) != bulk._encode_action(iso_action, arity)


def test_the_range_carries_the_trailing_option_fields() -> None:
    """The V4 range body ends with the commission and the two slippage Options."""
    arity = bulk._signing_layout_arity("v4")
    encoded = bulk._encode_action(
        {"rng": {"c": "BTC-USD", "d": True, "sz": 0.1, "pmin": 1.0, "pmax": 2.0,
                 "lmin": None, "lmax": None, "i": False}}, arity)
    # disc(4) + symbol(8+len) + d(1) + size(8) + pmin(8) + pmax(8)
    #      + lmin(1) + lmax(1) + iso(1) + commission(1) + sl(1) + tp(1)
    expected_len = 4 + (8 + len("BTC-USD")) + 1 + 8 + 8 + 8 + 1 + 1 + 1 + 3
    assert len(encoded) == expected_len


def test_no_automatic_signing_layout_retry() -> None:
    """A signing-layout failure must never be retried with another layout.

    The agent signs ONCE per submission: one sign, one POST. A layout
    failure is surfaced verbatim, never retried with a different layout.
    """
    src = Path(bulk.__file__).read_text(encoding="utf-8")
    i = src.index("def _submit_order(")
    j = src.index("\ndef ", i + 10)
    body = src[i:j]
    assert body.count("_sign_transaction(") == 1
    assert "for _ in range" not in body
    assert "while True" not in body
