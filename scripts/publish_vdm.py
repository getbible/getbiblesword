#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Distribute the verified files of an existing getBibleSword release on VDM."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

REPOSITORY = 'getbible/getbiblesword'
TAG = re.compile(r'v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)')


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def upstream_assets(tag, metadata):
    if (not TAG.fullmatch(tag) or metadata['tag_name'] != tag or metadata['draft']
            or metadata['prerelease'] or type(metadata['id']) is not int):
        raise RuntimeError(f'Expected a published stable release for {tag}')
    version = tag[1:]
    assets = {a['name']: a for a in metadata['assets']}
    sword = [name for name in assets if re.fullmatch(r'sword-[0-9]+\.[0-9]+\.[0-9]+\.tar\.gz', name)]
    if len(sword) != 1:
        raise RuntimeError('Release must include the corresponding CrossWire SWORD source')
    archives = [f'getbiblesword-{version}-linux-{arch}.tar.gz' for arch in ('x86_64', 'arm64')] + sword
    expected = set(archives) | {name + '.sha256' for name in archives}
    if set(assets) != expected or len(assets) != len(metadata['assets']):
        raise RuntimeError('Release asset set differs from the two architecture and SWORD source archives and checksums')
    return assets, archives


def prepare_release(tag, metadata, commit, directory):
    assets, archives = upstream_assets(tag, metadata)
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise RuntimeError('Expected the full release tag commit SHA')
    digests = {}
    for name, asset in assets.items():
        path = directory / name
        digest = sha256(path)
        if (asset['state'] != 'uploaded' or path.stat().st_size != asset['size']
                or asset['digest'] != 'sha256:' + digest):
            raise RuntimeError(f'Published release metadata disagrees with {name}')
        digests[name] = digest
    for name in archives:
        checksum = (directory / (name + '.sha256')).read_text(encoding='ascii')
        if checksum != f'{digests[name]}  {name}\n':
            raise RuntimeError(f'Release checksum disagrees with {name}')

    version = tag[1:]
    source = f'getbiblesword-{version}-source.tar.gz'
    digests[source] = sha256(directory / source)
    sidecar = directory / (source + '.sha256')
    sidecar.write_text(f'{digests[source]}  {source}\n', encoding='ascii')
    digests[sidecar.name] = sha256(sidecar)
    manifest = {'schema': 'getbiblesword-distribution/v1', 'repository': REPOSITORY,
                'version': version, 'tag': tag, 'source_commit': commit,
                'release_id': metadata['id'], 'assets': digests}
    (directory / 'release.json').write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n', encoding='ascii')
    return manifest


def gh_api(endpoint):
    return json.loads(subprocess.check_output(['gh', 'api', f'repos/{REPOSITORY}/{endpoint}']))


def stage_release(tag, directory):
    if not TAG.fullmatch(tag):
        raise RuntimeError(f'Invalid stable release tag: {tag}')
    metadata = gh_api(f'releases/tags/{tag}')
    assets, _ = upstream_assets(tag, metadata)
    commit = subprocess.check_output(['git', 'rev-parse', '--verify', f'refs/tags/{tag}^{{commit}}'], text=True).strip()
    if subprocess.check_output(['git', 'show', f'{commit}:VERSION'], text=True).strip() != tag[1:]:
        raise RuntimeError(f'Tag {tag} and the tagged source VERSION disagree')
    for name, asset in assets.items():
        with (directory / name).open('wb') as stream:
            subprocess.run(['gh', 'api', '-H', 'Accept: application/octet-stream',
                            f"repos/{REPOSITORY}/releases/assets/{asset['id']}"], stdout=stream, check=True)
    version = tag[1:]
    raw = directory / 'source.tar'
    subprocess.run(['git', '-c', 'tar.umask=0002', 'archive', '--format=tar',
                    f'--prefix=getbiblesword-{version}/', f'--output={raw}', commit], check=True)
    with (directory / f'getbiblesword-{version}-source.tar.gz').open('wb') as stream:
        subprocess.run(['gzip', '-n', '-9', '-c', str(raw)], stdout=stream, check=True)
    return prepare_release(tag, metadata, commit, directory)


def write_install_guide(commit, version, origin, directory):
    """Use the tagged instructions, or the original guide for releases predating it."""
    path = 'docs/package-install.md.in'
    source = f'{commit}:{path}'
    if subprocess.run(['git', 'cat-file', '-e', source], stderr=subprocess.DEVNULL).returncode:
        additions = subprocess.check_output([
            'git', 'log', '--first-parent', '--reverse', '--diff-filter=A',
            '--format=%H', 'HEAD', '--', path,
        ], text=True).splitlines()
        if not additions:
            raise RuntimeError(f'No committed package guide in publisher history: {path}')
        first_guide = additions[0]
        ancestry = subprocess.run(['git', 'merge-base', '--is-ancestor', first_guide, commit])
        if ancestry.returncode != 1:
            raise RuntimeError(f'Expected the tagged package guide at {source}')
        source = f'{first_guide}:{path}'
    guide = subprocess.check_output(['git', 'show', source], text=True, encoding='utf-8')
    (directory / 'INSTALL.md').write_text(
        guide.replace('@VERSION@', version).replace('@REGISTRY_ORIGIN@', origin), encoding='utf-8',
    )


def http_transfer(url, destination=None, source=None, auth=None):
    command = ['curl', '--disable', '--silent', '--show-error', '--proto', '=https',
               '--connect-timeout', '15', '--max-time', '240', '--write-out', '%{http_code}']
    headers = None
    if source is None:
        command += ['--location', '--proto-redir', '=https', '--header', 'Cache-Control: no-cache',
                    '--output', str(destination)]
        url += f'?verify={uuid.uuid4().hex}'
    else:
        # A credential is sent to the configured origin only, on a single PUT without redirects.
        headers = b'Authorization: Basic ' + base64.b64encode(auth.encode()) + b'\n'
        command += ['--header', '@-', '--upload-file', str(source), '--output', os.devnull]
    result = subprocess.run([*command, url], input=headers, stdout=subprocess.PIPE)
    return int(result.stdout) if result.returncode == 0 else 0


def publish_file(path, url, auth):
    expected = sha256(path)
    with tempfile.TemporaryDirectory() as temporary:
        readback = Path(temporary) / 'public'

        def verify():
            status = http_transfer(url, destination=readback)
            if status == 200 and sha256(readback) != expected:
                raise RuntimeError(f'Existing public bytes conflict with {path.name} at {url}')
            return status

        status = verify()
        if status == 200:
            return
        if status != 404:
            raise RuntimeError(f'Anonymous read of {url} returned HTTP {status}')
        written = http_transfer(url, source=path, auth=auth)
        if written not in (0, 200, 201, 202, 204, 408, 409, 429) and not 500 <= written < 600:
            raise RuntimeError(f'Upload of {url} returned HTTP {written}')
        for delay in (0, 2, 4, 8, 16, 32):
            if delay:
                time.sleep(delay)
            status = verify()
            if status == 200:
                return
            if status not in (0, 404, 408, 429) and not 500 <= status < 600:
                break
        raise RuntimeError(f'Could not verify {url} after PUT {written}, last GET {status}. Rerun to resume.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tag', help='published stable GitHub release tag, e.g. v0.4.0')
    args = parser.parse_args()
    origin = os.environ.get('VDM_PACKAGES_URL', '')
    if not re.fullmatch(r'https://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/?', origin):
        raise RuntimeError('Set VDM_PACKAGES_URL to the HTTPS origin of the package registry')
    registry = f"{origin.rstrip('/')}/api/packages/getBible/generic"
    user = os.environ.pop('VDM_PACKAGES_USER', '')
    token = os.environ.pop('VDM_PACKAGES_TOKEN', '')
    if not user or not token:
        raise RuntimeError('Configure VDM_PACKAGES_USER and VDM_PACKAGES_TOKEN for the getBible package owner')
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        manifest = stage_release(args.tag, directory)
        version = manifest['version']
        auth = f'{user}:{token}'
        write_install_guide(manifest['source_commit'], version, origin.rstrip('/'), directory)
        # Keep existing machine manifests immutable when adding human-readable instructions.
        for name in [*sorted(manifest['assets']), 'INSTALL.md', 'release.json']:
            url = f'{registry}/getbiblesword/{version}/{name}'
            publish_file(directory / name, url, auth)
            print(f'Verified {url}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError, KeyError, ValueError) as exc:
        sys.exit(str(exc))
