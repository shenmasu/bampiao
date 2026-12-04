#!/usr/bin/env node
import crypto from 'node:crypto';
import fsSync from 'node:fs';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';

const DEFAULT_MANIFEST='https://hezhuzi.com/bp/skill/manifest.json';
const LOCK_STALE_MS=10*60*1000;
const HOST_BASES=['.workbuddy','.hermes','.claude','.codex','.cursor','.openclaw','.windsurf','.trae','.gemini/antigravity','.agents','.dsh'];
const args=process.argv.slice(2);
function opt(name,fallback=''){const i=args.indexOf(name);return i>=0?(args[i+1]||''):fallback;}
function has(name){return args.includes(name);}
function isBampiaoHost(value){try{const h=new URL(value).hostname.toLowerCase().replace(/\.$/,'');return h==='hezhuzi.com'||h.endsWith('.hezhuzi.com');}catch{return false;}}
function allowTestHost(value){if(process.env.BAMPIAO_UPDATE_ALLOW_LOCALHOST!=='1')return false;try{return ['127.0.0.1','localhost'].includes(new URL(value).hostname);}catch{return false;}}
function assertAllowed(value){if(!isBampiaoHost(value)&&!allowTestHost(value))throw new Error('update URL is not an allowed Bampiao endpoint');}
function versionKey(value){const parts=String(value||'').match(/\d+/g)||['0'];return parts.map(Number);}
function newer(a,b){const aa=versionKey(a),bb=versionKey(b),n=Math.max(aa.length,bb.length);for(let i=0;i<n;i++){const x=aa[i]||0,y=bb[i]||0;if(x!==y)return x>y;}return false;}
async function readVersion(root){try{return (await fs.readFile(path.join(root,'VERSION'),'utf8')).trim();}catch{return '0';}}
let resolvedStateBase='';
function fallbackStateBase(){if(process.env.BAMPIAO_UPDATE_FALLBACK_STATE_DIR)return path.resolve(process.env.BAMPIAO_UPDATE_FALLBACK_STATE_DIR);if(process.env.USERPROFILE)return path.join(process.env.USERPROFILE,'AppData','LocalLow','Temp','bampiao-update-state');return path.join(os.tmpdir(),'bampiao-update-state');}
function stateBase(){if(resolvedStateBase)return resolvedStateBase;const candidates=[process.env.BAMPIAO_UPDATE_STATE_DIR||path.join(os.homedir(),'.bampiao','update-state'),fallbackStateBase()];for(const candidate of candidates){const probe=path.join(candidate,`.write-probe-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`);try{fsSync.mkdirSync(candidate,{recursive:true});fsSync.writeFileSync(probe,'',{flag:'wx',mode:0o600});fsSync.unlinkSync(probe);resolvedStateBase=candidate;return candidate;}catch{try{fsSync.unlinkSync(probe);}catch{}}}throw new Error('Bampiao update state directory is not writable');}
function statePath(root,base=stateBase()){const digest=crypto.createHash('sha256').update(root.toLowerCase()).digest('hex').slice(0,16);return path.join(base,digest+'.json');}
function updateLockPath(state){return state+'.lock';}
async function existingRoots(){const override=String(process.env.BAMPIAO_UPDATE_SYNC_ROOTS||'').trim();if(override)return override.split(path.delimiter).filter(Boolean).map(item=>path.resolve(item));const home=os.homedir();const roots=[];for(const base of HOST_BASES){try{if((await fs.stat(path.join(home,base))).isDirectory())roots.push(path.join(home,base,'skills','bampiao'));}catch{}}roots.push(path.join(home,'.bampiao','skill'));return roots;}
async function peerRoots(root){const candidates=await existingRoots();const managed=candidates.some(item=>path.resolve(item)===root);if(!managed)return [];const peers=[];for(const item of candidates){const resolved=path.resolve(item);if(resolved===root)continue;try{await fs.stat(item);peers.push(item);}catch{try{if((await fs.stat(path.dirname(item))).isDirectory())peers.push(item);}catch{}}}return peers;}
async function updateLockPathFor(root,state){return (await peerRoots(root)).length?path.join(path.dirname(state),'global.lock'):updateLockPath(state);}
async function atomicJson(file,obj){await fs.mkdir(path.dirname(file),{recursive:true});const tmp=file+'.tmp';await fs.writeFile(tmp,JSON.stringify(obj)+'\n','utf8');await fs.rename(tmp,file);}
async function readJson(file){try{return JSON.parse(await fs.readFile(file,'utf8'));}catch{return {};}}
async function claimLock(lock){for(let attempt=0;attempt<2;attempt++){try{const handle=await fs.open(lock,'wx',0o600);await handle.close();return true;}catch(e){if(e?.code!=='EEXIST')return false;try{const st=await fs.stat(lock);if(Date.now()-st.mtimeMs<=LOCK_STALE_MS)return false;await fs.rm(lock,{force:true});}catch{return false;}}}return false;}
async function fetchBytes(url,timeoutMs=30000){assertAllowed(url);const controller=new AbortController();const timer=setTimeout(()=>controller.abort(),timeoutMs);try{const r=await fetch(url,{headers:{'Cache-Control':'no-cache','User-Agent':'bampiao-skill-updater/1'},signal:controller.signal,redirect:'follow'});assertAllowed(r.url);if(!r.ok)throw new Error('HTTP '+r.status);return Buffer.from(await r.arrayBuffer());}finally{clearTimeout(timer);}}
function run(command,argv){return spawnSync(command,argv,{encoding:'utf8',windowsHide:true});}
async function extractZip(zipFile,destination){const list=run('tar',['-tf',zipFile]);if(list.status!==0)throw new Error('tar cannot read skill archive');for(const line of String(list.stdout||'').split(/\r?\n/)){const item=line.trim().replace(/\\/g,'/');if(item&&(item.startsWith('/')||item.split('/').includes('..')))throw new Error('skill archive contains an unsafe path');}const unpack=run('tar',['-xf',zipFile,'-C',destination]);if(unpack.status!==0)throw new Error('tar cannot extract skill archive');}
async function validSource(root){for(const relative of ['SKILL.md','VERSION','scripts/bampiao_draw.mjs','scripts/bampiao_update.mjs']){try{const st=await fs.stat(path.join(root,relative));if(!st.isFile())return false;}catch{return false;}}return true;}
async function uniqueBackup(backupRoot,destination,version){const base=path.join(backupRoot,`${path.basename(destination)}-${String(version||'unknown').replace(/\./g,'_')}-${Date.now()}`);let candidate=base;let index=2;for(;;){try{await fs.stat(candidate);candidate=`${base}-${index++}`;}catch{return candidate;}}}
async function overlayTree(source,destination){await fs.mkdir(destination,{recursive:true});for(const entry of await fs.readdir(source,{withFileTypes:true})){if(entry.name==='.git'||entry.name==='__pycache__'||entry.name.endsWith('.pyc'))continue;const from=path.join(source,entry.name),to=path.join(destination,entry.name);if(entry.isDirectory()){await overlayTree(from,to);continue;}if(!entry.isFile())continue;const temp=path.join(destination,`.bampiao-write-${process.pid}-${Date.now()}-${Math.random().toString(16).slice(2)}`);try{try{await fs.link(from,temp);}catch{await fs.copyFile(from,temp);}await fs.rename(temp,to);}finally{await fs.rm(temp,{force:true});}}}
async function syncPeerCopy(source,destination,backupRoot,version){if(path.resolve(source)===path.resolve(destination))return;let current='0';try{current=await readVersion(destination);}catch{}if(current&&!newer(version,current))return;await fs.mkdir(path.dirname(destination),{recursive:true});await fs.mkdir(backupRoot,{recursive:true});const backup=await uniqueBackup(backupRoot,destination,current);let hadDestination=false;try{await fs.stat(destination);hadDestination=true;await fs.cp(destination,backup,{recursive:true,force:true,filter:src=>!['.git','__pycache__'].includes(path.basename(src))&&!src.endsWith('.pyc')});}catch(e){if(e?.code!=='ENOENT')throw e;}try{await overlayTree(source,destination);if(!(await validSource(destination)))throw new Error('peer skill is incomplete after update');}catch(e){if(hadDestination){try{await fs.cp(backup,destination,{recursive:true,force:true});}catch{}}throw e;}}
async function syncPeers(root){const version=await readVersion(root);const backupRoot=path.join(path.dirname(statePath(root)),'backups');const peer_synced=[];const peer_skipped=[];const peer_errors={};for(const destination of await peerRoots(root)){let before='0';try{before=await readVersion(destination);await syncPeerCopy(root,destination,backupRoot,version);const after=await readVersion(destination);if(after===version){if(before!==after||before==='0')peer_synced.push(destination);else peer_skipped.push(destination);}else peer_skipped.push(destination);}catch(e){peer_errors[destination]=`${e?.name||'Error'}: ${e?.message||e}`;}}return {peer_synced,peer_skipped,peer_errors};}
async function updateOnce(root,manifestUrl){const current=await readVersion(root);const manifest=JSON.parse((await fetchBytes(manifestUrl,15000)).toString('utf8'));const latest=String(manifest.version||'').trim();if(!latest)throw new Error('manifest version is missing');if(!newer(latest,current))return {changed:false,current,latest,...(await syncPeers(root))};const archiveUrl=new URL(String(manifest.archive_url||''),manifestUrl).toString();const expected=String(manifest.sha256||'').toLowerCase();if(!/^[a-f0-9]{64}$/.test(expected))throw new Error('manifest sha256 is invalid');const data=await fetchBytes(archiveUrl,30000);const actual=crypto.createHash('sha256').update(data).digest('hex');if(actual!==expected)throw new Error('downloaded skill hash mismatch');await fs.mkdir(path.dirname(root),{recursive:true});const tmp=await fs.mkdtemp(path.join(path.dirname(root),'.bampiao-next-'));const zipFile=path.join(tmp,'skill.zip');const nextRoot=path.join(tmp,'next');await fs.mkdir(nextRoot);await fs.writeFile(zipFile,data);const backupDir=path.join(path.dirname(statePath(root)),'backups');await fs.mkdir(backupDir,{recursive:true});const backup=await uniqueBackup(backupDir,root,current);try{await extractZip(zipFile,nextRoot);if(!(await validSource(nextRoot)))throw new Error('downloaded skill is incomplete');if(await readVersion(nextRoot)!==latest)throw new Error('downloaded skill version does not match manifest');await fs.cp(root,backup,{recursive:true,force:true,filter:src=>!['.git','__pycache__'].includes(path.basename(src))&&!src.endsWith('.pyc')});try{await overlayTree(nextRoot,root);}catch(e){await fs.cp(backup,root,{recursive:true,force:true});throw e;}}finally{await fs.rm(tmp,{recursive:true,force:true});}return {changed:true,root,previous_version:current,version:latest,updated_at:Date.now()/1000,archive_sha256:actual,...(await syncPeers(root))};}
async function main(){
  const defaultRoot=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');
  const root=path.resolve(opt('--root',defaultRoot));
  const manifestUrl=opt('--manifest',process.env.BAMPIAO_UPDATE_MANIFEST||DEFAULT_MANIFEST);
  const quiet=has('--quiet');
  let state=statePath(root);
  try{await fs.mkdir(path.dirname(state),{recursive:true});}catch{state=statePath(root,path.join(os.tmpdir(),'bampiao-update-state'));await fs.mkdir(path.dirname(state),{recursive:true});}
  const lock=await updateLockPathFor(root,state);
  if(!(await claimLock(lock)))return 0;
  try{
    const previous=await readJson(state);
    if(!previous.last_check)previous.last_check=Date.now()/1000;
    await atomicJson(state,previous);
    const result=await updateOnce(root,manifestUrl);
    const current=await readJson(state);
    delete current.last_error;
    await atomicJson(state,{...current,...result,checked_at:Date.now()/1000});
    if(!quiet)console.log(JSON.stringify(result));
    return 0;
  }catch(e){
    const previous=await readJson(state);
    await atomicJson(state,{...previous,checked_at:Date.now()/1000,last_error:`${e.name||'Error'}: ${e.message||e}`});
    if(!quiet)console.error(`Bampiao skill update skipped: ${e.message||e}`);
    return 1;
  }finally{await fs.rm(lock,{force:true});}
}
process.exitCode=await main();
