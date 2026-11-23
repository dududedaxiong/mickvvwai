#!/usr/bin/env bash
# mickvvwai 通用安装脚本 — 不含任何密钥;配置由参数(base64)传入
# 用法: bash install.sh <base64配置>  (由接入页短命令自动传入)
set -e
B64="$1"; [ -n "$B64" ] || { echo '缺少配置参数:请用接入页生成的短命令执行'; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo '需要 python3'; exit 1; }
export MW_CFG="$B64"
python3 - <<'PY'
import os,sys,json,base64,time,shutil,datetime
try: import yaml
except ImportError: print('need pyyaml: pip3 install pyyaml');sys.exit(3)
c=json.loads(base64.b64decode(os.environ['MW_CFG']).decode('utf-8'))
if int(time.time())-int(c['g'])>3600: print('x 配置已过期(>1h),请回页面重新生成短命令');sys.exit(1)
D=os.path.expanduser(c['d']);os.makedirs(D,exist_ok=True);ts=datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
for f in ('.env','config.yaml'):
 p=os.path.join(D,f)
 if os.path.exists(p): shutil.copy(p,p+'.bak-'+ts);print('backup:',f)
u={'TELEGRAM_BOT_TOKEN':c['t'],'GATEWAY_ADMIN_KEY':c['a'],c['e']:c['k']}
if c.get('u'): u['TELEGRAM_ADMIN_ID']=c['u']
p=os.path.join(D,'.env');L=[];seen=set()
if os.path.exists(p):
 for r in open(p,encoding='utf-8'):
  k=r.split('=',1)[0].strip() if '=' in r and not r.lstrip().startswith('#') else None
  if k in u:
   if k not in seen: L.append(k+'='+u[k]+'\n');seen.add(k)
  else: L.append(r if r.endswith('\n') else r+'\n')
for k,v in u.items():
 if k not in seen: L.append(k+'='+v+'\n')
open(p,'w',encoding='utf-8').write(''.join(L));os.chmod(p,0o600)
p=os.path.join(D,'config.yaml');cfg={}
if os.path.exists(p) and os.path.getsize(p)>0: cfg=yaml.safe_load(open(p,encoding='utf-8')) or {}
pr=dict(c['p']);pr['api_key_env']=c['e']
cfg['providers']=[x for x in (cfg.get('providers') or []) if not(isinstance(x,dict) and x.get('id')==pr['id'])]+[pr]
m=cfg.get('model') or {};m.update(provider=pr['id'],default=c['m'])
if c.get('b'): m['fallback_providers']=[{'model':x} for x in c['b']]
cfg['model']=m;g=cfg.get('gateway') or {};g['admin_gate']=True;cfg['gateway']=g
o=yaml.safe_dump(cfg,allow_unicode=True,sort_keys=False);yaml.safe_load(o);open(p,'w',encoding='utf-8').write(o);print('ok: .env + config.yaml merged ->',D)
PY
if command -v pm2 >/dev/null 2>&1 && pm2 describe mickvvwai >/dev/null 2>&1;then pm2 restart mickvvwai;elif systemctl list-unit-files 2>/dev/null|grep -q '^mickvvwai\.service';then systemctl restart mickvvwai;elif command -v docker >/dev/null 2>&1 && docker ps -a --format '{{.Names}}'|grep -qx mickvvwai;then docker restart mickvvwai;else echo '未自动重启,请手动: pm2 restart mickvvwai / docker restart mickvvwai / Altare面板重部署';fi
echo '完成: 给机器人发消息验证,再发 /model /pmodels 核对'
[ -n "$HISTFILE" ] && [ -f "$HISTFILE" ] && sed -i '/mw-install/d;/install.sh/d' "$HISTFILE" 2>/dev/null||true
echo '提示: 粘贴的短命令会留在 shell history,建议执行后 history -c 并检查 ~/.bash_history / ~/.zsh_history'
