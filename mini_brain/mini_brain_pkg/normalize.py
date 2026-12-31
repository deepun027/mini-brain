"""NFKC/大小写/同音/同义归一（plain_norm/normalize）。"""

import argparse
import ast
import builtins
import array
import difflib
import hmac
import html as html_lib
import io
import json
import math
import pathlib
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .config import ALIAS_MAP, HOMO_MAP, PUNCT, STOP_PHRASES


def _canonical(s):
    """同义/俗称归一（长词优先），例如 西红柿/圣女果 -> 番茄。"""
    for w in sorted(ALIAS_MAP, key=len, reverse=True):
        if w in s:
            s = s.replace(w, ALIAS_MAP[w])
    return s


def _base_norm(text):
    # NFKC：全角->半角、兼容字符归一；casefold：英文大小写归一
    s = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return PUNCT.sub("", s)


def normalize(text):
    s = _base_norm(text)
    for p in sorted(STOP_PHRASES, key=len, reverse=True):
        s = s.replace(p, "")
    return _canonical("".join(HOMO_MAP.get(ch, ch) for ch in s))


def plain_norm(text):
    return _canonical("".join(HOMO_MAP.get(ch, ch) for ch in _base_norm(text)))


