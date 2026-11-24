"""Pull public Docker Hub content through existing host proxy; verify all hashes.

No system or daemon proxy settings are changed. The official registry manifest,
compressed layers and uncompressed diff IDs are verified before docker load.
Only task-owned expanded layers/archive are removed; compressed cache is kept.
"""
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import threading
from concurrent.futures import ThreadPoolExecutor
import httpx

HERE=Path(__file__).resolve().parent
CACHE=HERE/'image-cache'
PROXY=os.environ.get('SWE_IMAGE_PROXY') or None
PROGRESS_LOCK=threading.Lock()


def emit(kind,**data):
    row={'time_unix':time.time(),'kind':kind,**data}
    with PROGRESS_LOCK:
        print(json.dumps(row),flush=True)
        with (HERE/'image-progress.jsonl').open('a',encoding='utf-8') as stream:
            stream.write(json.dumps(row)+'\n')


def checked_digest(value):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}',value):
        raise ValueError('unsupported registry digest')
    return value.split(':')[1]


def file_digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()


def download_ranges(client,repo,digest,token,size,target):
    chunk_size=4*1024*1024
    count=(size+chunk_size-1)//chunk_size
    def fetch(index):
        start=index*chunk_size
        end=min(size-1,start+chunk_size-1)
        part=CACHE/(checked_digest(digest)+f'.range-{index:04d}')
        if part.exists() and part.stat().st_size==end-start+1:
            return part
        current_token=token
        for attempt in range(1,4):
            try:
                with client.stream('GET',f'https://registry-1.docker.io/v2/{repo}/blobs/{digest}',
                    headers={'Authorization':'Bearer '+current_token,'Range':f'bytes={start}-{end}'}) as response:
                    if response.status_code==401:
                        auth=client.get('https://auth.docker.io/token',params={'service':'registry.docker.io','scope':f'repository:{repo}:pull'})
                        auth.raise_for_status()
                        current_token=auth.json()['token']
                        continue
                    response.raise_for_status()
                    if response.status_code!=206 or response.headers.get('content-range')!=f'bytes {start}-{end}/{size}':
                        raise ValueError('registry did not honor requested byte range')
                    with part.open('wb') as output:
                        for chunk in response.iter_raw(64*1024):
                            if shutil.disk_usage(CACHE).free<6*1024**3:
                                raise OSError('disk reserve reached')
                            output.write(chunk)
                if part.stat().st_size!=end-start+1:
                    raise ValueError('incomplete range response')
                emit('range_downloaded',digest=digest,range=index+1,total=count)
                return part
            except httpx.TransportError as error:
                emit('range_transport_retry',digest=digest,range=index+1,attempt=attempt,error_type=type(error).__name__)
                if attempt==3:
                    raise
        raise RuntimeError('range download incomplete')
    emit('ranged_blob_started',digest=digest,mb=round(size/1024**2,1),ranges=count,workers=4)
    with ThreadPoolExecutor(max_workers=4) as pool:
        parts=list(pool.map(fetch,range(count)))
    h=hashlib.sha256()
    pending=CACHE/(checked_digest(digest)+'.partial')
    with pending.open('wb') as output:
        for part in parts:
            with part.open('rb') as source:
                for chunk in iter(lambda:source.read(1024*1024),b''):
                    h.update(chunk)
                    output.write(chunk)
    if h.hexdigest()!=checked_digest(digest):
        raise ValueError('reassembled blob hash mismatch')
    pending.replace(target)
    for part in parts:
        part.resolve().relative_to(CACHE.resolve())
        part.unlink()
    emit('blob_downloaded',digest=digest,bytes=size)
    return target


def download(client,repo,digest,token,size):
    name=checked_digest(digest)
    target=CACHE/(name+'.blob')
    if target.exists() and file_digest(target)==name:
        emit('blob_cached',digest=digest,bytes=target.stat().st_size)
        return target
    if size>4*1024*1024:
        return download_ranges(client,repo,digest,token,size,target)
    part=CACHE/(name+'.partial')
    current_token=token
    for attempt in range(1,4):
        h=hashlib.sha256()
        try:
            emit('blob_downloading',digest=digest,attempt=attempt)
            with client.stream('GET',f'https://registry-1.docker.io/v2/{repo}/blobs/{digest}',
                headers={'Authorization':'Bearer '+current_token}) as response:
                if response.status_code==401:
                    auth=client.get('https://auth.docker.io/token',params={'service':'registry.docker.io','scope':f'repository:{repo}:pull'})
                    auth.raise_for_status()
                    current_token=auth.json()['token']
                    emit('public_registry_token_refreshed',digest=digest)
                    continue
                response.raise_for_status()
                with part.open('wb') as output:
                    for chunk in response.iter_raw(64*1024):
                        if shutil.disk_usage(CACHE).free<6*1024**3:
                            raise OSError('disk reserve reached')
                        output.write(chunk)
                        h.update(chunk)
            if h.hexdigest()!=name:
                raise ValueError('registry blob hash mismatch')
            part.replace(target)
            emit('blob_downloaded',digest=digest,bytes=target.stat().st_size)
            return target
        except httpx.TransportError as error:
            emit('blob_transport_retry',digest=digest,attempt=attempt,error_type=type(error).__name__)
            if attempt==3:
                raise
    raise RuntimeError('blob download incomplete')


def main(image):
    CACHE.mkdir(exist_ok=True)
    if not image.startswith('swebench/') or not re.fullmatch(r'[A-Za-z0-9_./:-]+',image):
        raise ValueError('expected a public SWE-bench Docker Hub reference')
    repo,tag=image.rsplit(':',1)
    task_name=repo.split('/')[-1]
    unpack=CACHE/(task_name+'-expanded')
    archive=CACHE/(task_name+'.tar')
    evidence=HERE/'image-evidence'
    evidence.mkdir(exist_ok=True)
    accept=','.join(['application/vnd.oci.image.index.v1+json','application/vnd.docker.distribution.manifest.list.v2+json',
                     'application/vnd.oci.image.manifest.v1+json','application/vnd.docker.distribution.manifest.v2+json'])
    with httpx.Client(proxy=PROXY,timeout=httpx.Timeout(120,connect=30),follow_redirects=True) as client:
        auth=client.get('https://auth.docker.io/token',params={'service':'registry.docker.io','scope':f'repository:{repo}:pull'})
        auth.raise_for_status()
        token=auth.json()['token']
        headers={'Authorization':'Bearer '+token,'Accept':accept}
        response=client.get(f'https://registry-1.docker.io/v2/{repo}/manifests/{tag}',headers=headers)
        response.raise_for_status()
        index_digest='sha256:'+hashlib.sha256(response.content).hexdigest()
        manifest=response.json()
        manifest_digest=index_digest
        if 'manifests' in manifest:
            selected=[d for d in manifest['manifests'] if d.get('platform',{}).get('os')=='linux' and d.get('platform',{}).get('architecture')=='amd64']
            if len(selected)!=1:
                raise ValueError('expected one linux/amd64 descriptor')
            manifest_digest=selected[0]['digest']
            checked_digest(manifest_digest)
            response=client.get(f'https://registry-1.docker.io/v2/{repo}/manifests/{manifest_digest}',headers=headers)
            response.raise_for_status()
            if 'sha256:'+hashlib.sha256(response.content).hexdigest()!=manifest_digest:
                raise ValueError('manifest hash mismatch')
            manifest=response.json()
        manifest_bytes=response.content
        emit('official_manifest_verified',image=image,digest=manifest_digest,
             compressed_mb=round(sum(d['size'] for d in manifest['layers'])/1024**2,1))
        config_descriptor=manifest['config']
        config_path=download(client,repo,config_descriptor['digest'],token,config_descriptor['size'])
        config=json.loads(config_path.read_bytes())
        diff_ids=config['rootfs']['diff_ids']
        if len(diff_ids)!=len(manifest['layers']):
            raise ValueError('config/layer count mismatch')
        unpack.mkdir(exist_ok=True)
        layers=[]
        for number,(descriptor,diff_id) in enumerate(zip(manifest['layers'],diff_ids),1):
            blob=download(client,repo,descriptor['digest'],token,descriptor['size'])
            layer=unpack/(checked_digest(diff_id)+'.tar')
            h=hashlib.sha256()
            with blob.open('rb') as raw:
                gz=raw.read(2)==b'\x1f\x8b'
            with (gzip.open(blob,'rb') if gz else blob.open('rb')) as source,layer.open('wb') as output:
                for chunk in iter(lambda:source.read(1024*1024),b''):
                    if shutil.disk_usage(CACHE).free<6*1024**3:
                        raise OSError('disk reserve reached')
                    h.update(chunk)
                    output.write(chunk)
            if h.hexdigest()!=checked_digest(diff_id):
                raise ValueError('uncompressed layer hash mismatch')
            layers.append(layer)
            emit('layer_verified',image=image,layer=number,total=len(diff_ids),uncompressed_mb=round(layer.stat().st_size/1024**2,1))
        total=sum(d['size'] for d in manifest['layers'])
        if shutil.disk_usage(CACHE).free < total+6*1024**3:
            raise OSError('insufficient archive disk reserve')
        # OCI keeps the official compressed blobs and manifest bytes unchanged.
        # Docker archive import regenerates manifests from uncompressed layers.
        imported_index={'schemaVersion':2,'mediaType':'application/vnd.oci.image.index.v1+json','manifests':[{
            'mediaType':manifest['mediaType'],'digest':manifest_digest,'size':len(manifest_bytes),
            'platform':{'architecture':'amd64','os':'linux'},
            'annotations':{'io.containerd.image.name':'docker.io/'+image,
                           'org.opencontainers.image.ref.name':tag}}]}
        index_bytes=json.dumps(imported_index,separators=(',',':')).encode()
        archive_index_digest='sha256:'+hashlib.sha256(index_bytes).hexdigest()
        def add_bytes(output,name,body):
            info=tarfile.TarInfo(name)
            info.size=len(body)
            output.addfile(info,io.BytesIO(body))
        with tarfile.open(archive,'w') as output:
            add_bytes(output,'oci-layout',b'{"imageLayoutVersion":"1.0.0"}')
            add_bytes(output,'index.json',index_bytes)
            add_bytes(output,'blobs/sha256/'+checked_digest(manifest_digest),manifest_bytes)
            output.add(config_path,arcname='blobs/sha256/'+checked_digest(config_descriptor['digest']))
            for descriptor in manifest['layers']:
                blob=CACHE/(checked_digest(descriptor['digest'])+'.blob')
                output.add(blob,arcname='blobs/sha256/'+checked_digest(descriptor['digest']))
        emit('docker_import_started',image=image,archive_gb=round(archive.stat().st_size/1024**3,2))
        loaded=subprocess.run(['docker','load','--input',str(archive)],capture_output=True,text=True,timeout=600)
        if loaded.returncode:
            raise RuntimeError('docker load failed')
        inspected=subprocess.run(['docker','image','inspect',image],capture_output=True,text=True,timeout=30)
        if inspected.returncode:
            raise ValueError('loaded image unavailable')
        actual=json.loads(inspected.stdout)[0]
        if actual['Id'] not in {config_descriptor['digest'],manifest_digest,archive_index_digest}:
            raise ValueError('loaded image content identity mismatch')
        if actual['RootFS']['Layers']!=diff_ids or actual['Os']!='linux' or actual['Architecture']!='amd64':
            raise ValueError('loaded platform or filesystem layers mismatch')
        record={'image':image,'registry':'registry-1.docker.io','proxy_scope':'this process only',
            'index_digest':index_digest,'manifest_digest':manifest_digest,'image_id':actual['Id'],
            'config_digest':config_descriptor['digest'],'archive_index_digest':archive_index_digest,
            'all_layer_hashes_verified':True,'rootfs_diff_ids_verified':True,'manifest':manifest}
        (evidence/(task_name+'.json')).write_text(json.dumps(record,indent=2),encoding='utf-8')
        for path in [archive,*layers]:
            path.resolve().relative_to(CACHE.resolve())
            path.unlink()
        unpack.rmdir()
        emit('official_image_imported',image=image,image_id=actual['Id'])


if __name__=='__main__':
    try:
        main(sys.argv[1])
    except BaseException as error:
        emit('image_transport_failed',error_type=type(error).__name__)
        raise SystemExit(1) from None
