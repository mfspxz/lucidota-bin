#!/usr/bin/env python3
"""Sanitize a review copy: redact secrets, censor profanity, drop binaries.

Usage:
  forreview-sanitize.py <src_path> <dst_path>        # single file -> sanitized file
  forreview-sanitize.py --tree <src_dir> <dst_dir>   # whole tree

Writes a JSON report to <dst>.report.json (single) or <dst_dir>/SANITIZE-REPORT.json (tree).
Binary (non-text) files are DROPPED from the output, never copied.
Text that cannot be decoded is dropped too.
"""
import json
import math
import os
import re
import sys
from collections import Counter

# --- secret patterns (mirrors ~/workspace/bin/secret-scrub.py) ---
PREFIX_PAT = re.compile(
    r'(?:(?<![A-Za-z0-9_])sk-[A-Za-z0-9_\-]{8,}|(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{8,}|(?<![A-Za-z0-9_])gho_[A-Za-z0-9]{8,}|'
    r'(?<![A-Za-z0-9_])ghu_[A-Za-z0-9]{8,}|(?<![A-Za-z0-9_])xox[bpras]-[A-Za-z0-9\-]{8,}|(?<![A-Za-z0-9_])AKIA[A-Z0-9]{16}|'
    r'(?<![A-Za-z0-9_])cfut_[A-Za-z0-9_\-]{8,}|(?<![A-Za-z0-9_])cfat_[A-Za-z0-9_\-]{8,}|(?<![A-Za-z0-9_])AIza[A-Za-z0-9_\-]{8,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)'
)
LONG_PAT = re.compile(r'[A-Za-z0-9_.\-~+/=]{32,}')
_PATH_SHAPE = re.compile(r'~?/[\w.\-~]+(?:/[\w.\-~]+)+')
_RUNID_SHAPE = re.compile(r'run-\d{8}T\d{6}Z(?:\.\d{6}-\d+)?-[0-9a-f]{8}(?:-a\d+)?')
_CLAIMID_SHAPE = re.compile(r'c\d+-[0-9a-f]{8}')
_CHAIN_HASH_RE = re.compile(r'[0-9a-f]{64}')
# generic key=value assignments with long values
ASSIGN_PAT = re.compile(r'(?i)(api[_-]?key|secret|token|password|passwd|pwd|auth)\s*[:=]\s*["\']?([A-Za-z0-9_\-~+/=]{8,})["\']?')


def _entropy(s: str) -> float:
    if not s:
        return 0.0
    c = Counter(s)
    n = len(s)
    return -sum((v / n) * math.log2(v / n) for v in c.values())


def _looks_like_secret(token: str) -> bool:
    if _PATH_SHAPE.search(token):
        return False
    if _RUNID_SHAPE.fullmatch(token):
        return False
    if _CLAIMID_SHAPE.fullmatch(token):
        return False
    if _CHAIN_HASH_RE.fullmatch(token):
        return False
    if re.fullmatch(r'[-_.~+/=]+', token):
        return False
    return _entropy(token) > 4.0


# --- profanity: censored to first letter + *** (word-boundary, case-insensitive) ---
_PROFANE = [
    'fuck', 'fucking', 'fucker', 'fucked', 'fuckin',
    'motherfucker', 'motherfucking',
    'shit', 'shitty', 'shat',
    'bitch', 'bitches',
    'bastard', 'bastards',
    'asshole', 'assholes',
    'dick', 'dicks',
    'cunt', 'cunts',
    'piss', 'pissed', 'pissing',
    'whore', 'whores',
    'slut', 'sluts',
    'tits',
]
PROF_PAT = re.compile(r'\b(' + '|'.join(sorted(_PROFANE, key=len, reverse=True)) + r')\b', re.IGNORECASE)


def _censor_profanity(m: re.Match) -> str:
    w = m.group(0)
    return w[0] + '***'


# --- slur/offensive watchlist: flagged for human review, NOT auto-edited ---
_SLURS = [
    'nigger', 'nigga', 'faggot', 'retard', 'retarded',
]
SLUR_PAT = re.compile(r'\b(' + '|'.join(_SLURS) + r')\b', re.IGNORECASE)


def is_binary(data: bytes) -> bool:
    if b'\x00' in data:
        return True
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        return True
    if not text:
        return False
    # mostly non-printable -> binary
    sample = text[:8000]
    nontext = sum(1 for ch in sample if ord(ch) < 9 or (13 < ord(ch) < 32 and ord(ch) != 27) or ord(ch) == 0xFFFD)
    return (nontext / max(len(sample), 1)) > 0.30


def sanitize_text(text: str, report: dict) -> str:
    def _redact_prefix(m):
        report['secrets_redacted'] += 1
        return '[REDACTED-SECRET]'

    def _redact_long(m):
        tok = m.group(0)
        if _looks_like_secret(tok):
            report['secrets_redacted'] += 1
            return '[REDACTED-TOKEN]'
        return tok

    def _redact_assign(m):
        report['secrets_redacted'] += 1
        return m.group(0)[:m.start(2) - m.start(0)] + '[REDACTED]'

    text = PREFIX_PAT.sub(_redact_prefix, text)
    text = LONG_PAT.sub(_redact_long, text)
    text = ASSIGN_PAT.sub(_redact_assign, text)

    def _censor(m):
        report['profanity_censored'] += 1
        return _censor_profanity(m)

    text = PROF_PAT.sub(_censor, text)
    slurs = SLUR_PAT.findall(text)
    if slurs:
        report['slur_flags'] += len(slurs)
    return text


def sanitize_file(src: str, dst: str) -> dict:
    report = {'src': src, 'secrets_redacted': 0, 'profanity_censored': 0,
              'slur_flags': 0, 'dropped_binary': False, 'error': None}
    try:
        with open(src, 'rb') as f:
            data = f.read()
    except OSError as e:
        report['error'] = str(e)
        return report
    if is_binary(data):
        report['dropped_binary'] = True
        return report
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        report['dropped_binary'] = True
        return report
    clean = sanitize_text(text, report)
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    with open(dst, 'w', encoding='utf-8') as f:
        f.write(clean)
    return report


def sanitize_tree(src_dir: str, dst_dir: str) -> dict:
    total = {'files_seen': 0, 'files_written': 0, 'binaries_dropped': 0,
             'secrets_redacted': 0, 'profanity_censored': 0,
             'slur_flag_files': [], 'errors': []}
    for root, _dirs, files in os.walk(src_dir):
        for name in files:
            src = os.path.join(root, name)
            rel = os.path.relpath(src, src_dir)
            dst = os.path.join(dst_dir, rel)
            total['files_seen'] += 1
            rep = sanitize_file(src, dst)
            if rep['error']:
                total['errors'].append({'file': rel, 'error': rep['error']})
            elif rep['dropped_binary']:
                total['binaries_dropped'] += 1
            else:
                total['files_written'] += 1
            total['secrets_redacted'] += rep['secrets_redacted']
            total['profanity_censored'] += rep['profanity_censored']
            if rep['slur_flags']:
                total['slur_flag_files'].append({'file': rel, 'hits': rep['slur_flags']})
    with open(os.path.join(dst_dir, 'SANITIZE-REPORT.json'), 'w') as f:
        json.dump(total, f, indent=2)
    return total


def sanitize_file_stream(src: str, dst: str) -> dict:
    """Line-by-line variant for very large files (low memory)."""
    report = {'src': src, 'secrets_redacted': 0, 'profanity_censored': 0,
              'slur_flags': 0, 'dropped_binary': False, 'error': None, 'streamed': True}
    try:
        with open(src, 'rb') as f:
            head = f.read(65536)
        if is_binary(head):
            report['dropped_binary'] = True
            return report
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        with open(src, 'r', encoding='utf-8', errors='strict') as fin, \
             open(dst, 'w', encoding='utf-8') as fout:
            for line in fin:
                fout.write(sanitize_text(line, report))
    except (OSError, UnicodeDecodeError) as e:
        report['error'] = str(e)
        report['dropped_binary'] = True
    return report


def main(argv):
    if len(argv) == 4 and argv[1] == '--stream':
        rep = sanitize_file_stream(argv[2], argv[3])
        print(json.dumps(rep, indent=2))
        return
    if len(argv) == 4 and argv[1] == '--tree':
        total = sanitize_tree(argv[2], argv[3])
        print(json.dumps({k: (len(v) if isinstance(v, list) else v)
                          for k, v in total.items() if k != 'slur_flag_files'}, indent=2))
        print('slur_flag_files:', len(total['slur_flag_files']))
        return
    if len(argv) == 3:
        rep = sanitize_file(argv[1], argv[2])
        with open(argv[2] + '.report.json', 'w') as f:
            json.dump(rep, f, indent=2)
        print(json.dumps(rep, indent=2))
        return
    print(__doc__)
    sys.exit(2)


if __name__ == '__main__':
    main(sys.argv)
