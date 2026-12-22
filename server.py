#!/usr/bin/env python3
"""LightCraft NAS gateway v53: RAW preview + phone sliders + XMP sync.
Tailscale-only. Approved-device token (hash only). NAS makes JPEG preview
from RAW (embedded preview first, LibRaw fallback), phone edits sliders,
result queued as XMP sidecar. Originals never overwritten.
"""
import base64, datetime, hashlib, math, hmac, io, json, os, re, secrets, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
DATA=Path(os.environ.get("DATA_DIR","/data")); PHOTOS=Path(os.environ.get("PHOTOS_DIR","/photos"))
ADMIN_TOKEN=os.environ.get("ADMIN_TOKEN",""); PORT=int(os.environ.get("PORT","8787"))
PREVIEW_MAX=int(os.environ.get("PREVIEW_MAX","2048")); STATE_FILE=DATA/"state.json"; LOCK=threading.Lock()
DATA_WRITABLE=True
try:
 DATA.mkdir(parents=True,exist_ok=True); _t=DATA/".write-test"; _t.write_text("ok"); _t.unlink()
except Exception:
 DATA_WRITABLE=False; DATA=Path("/tmp/lightcraft-data"); DATA.mkdir(parents=True,exist_ok=True); STATE_FILE=DATA/"state.json"
RAW_EXTS={".dng",".cr2",".cr3",".nef",".arw",".raf",".orf",".rw2",".pef",".srw",".iiq",".3fr"}
IMG_EXTS=RAW_EXTS|{".jpg",".jpeg",".png",".heic",".heif",".tif",".tiff",".webp"}
SLIDERS={"exposure":("Exposure2012",-5,5),"contrast":("Contrast2012",-100,100),
"highlights":("Highlights2012",-100,100),"shadows":("Shadows2012",-100,100),
"whites":("Whites2012",-100,100),"blacks":("Blacks2012",-100,100),
"temp":("Temperature",2000,50000),"tint":("Tint",-150,150),
"vibrance":("Vibrance",-100,100),"saturation":("Saturation",-100,100),
"clarity":("Clarity2012",-100,100),"texture":("Texture",-100,100),
"dehaze":("Dehaze",-100,100),"sharpness":("Sharpness",0,150),
"luminance_smoothing":("LuminanceSmoothing",0,100)}
def load(): return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"devices":{}}
def save(s):
 DATA.mkdir(parents=True,exist_ok=True); t=STATE_FILE.with_suffix(".tmp")
 t.write_text(json.dumps(s,ensure_ascii=False,indent=2)); t.replace(STATE_FILE)
def sha(s): return hashlib.sha256(s.encode()).hexdigest()
def safe_photo(name):
 if not PHOTOS.exists() or not name: return None
 root=PHOTOS.resolve(); p=(root/name).resolve()
 return p if p.is_relative_to(root) and p.is_file() and p.suffix.lower() in IMG_EXTS else None
def rel_name(p): return str(p.resolve().relative_to(PHOTOS.resolve()))
def stem_key(name): return hashlib.sha256(name.encode()).hexdigest()[:10]
def run(cmd,timeout=60):
 try:
  r=subprocess.run(cmd,capture_output=True,timeout=timeout)
  return r.stdout if r.returncode==0 else b""
 except Exception: return b""
def _jpeg_size(data):
 # JPEG SOF 마커에서 크기만 읽음 (전체 디코딩 없이 가장 큰 내장본 선택용)
 try:
  i=2
  while i+9<len(data):
   if data[i]!=0xFF: i+=1; continue
   m=data[i+1]
   if m in (0xC0,0xC1,0xC2):
    h=int.from_bytes(data[i+5:i+7],"big"); w=int.from_bytes(data[i+7:i+9],"big"); return w,h
   if m in (0xD8,0xD9) or 0xD0<=m<=0xD7: i+=2; continue
   ln=int.from_bytes(data[i+2:i+4],"big")
   if ln<2: break
   i+=2+ln
 except Exception: pass
 return 0,0
def embedded_jpegs(path):
 """내장 JPEG 전부 수집해 가장 큰 것부터. CR3는 PreviewImage가 1620px로
 작고 JpgFromRaw가 원본 크기인 경우가 많아, 첫 번째를 집으면 안 된다."""
 found=[]
 for tag in ("-JpgFromRaw","-PreviewImage","-OtherImage","-ThumbnailImage","-MPImage2"):
  out=run(["exiftool","-b",tag,str(path)],30)
  if len(out)>5000 and out[:2]==b"\xff\xd8":
   w,h=_jpeg_size(out); found.append((w*h,max(w,h),out,tag))
 found.sort(key=lambda x:(x[0],x[1]),reverse=True)
 return found
def raw_bytes(path):
 found=embedded_jpegs(path)
 if found: return found[0][2],"embedded"
 out=run(["dcraw_emu","-w","-h","-o","1","-Z","-",str(path)],120)  # v50: dcraw_emu의 -c는 float 인자, 표준출력은 -Z -
 return (out,"libraw") if len(out)>1000 else (b"","none")
def libraw_full(path):
 """LibRaw 전체 현상. 실패 이유를 삼키지 않고 (이미지, 오류문구) 반환.
 성공본은 디스크 캐시해 재내보내기 때 다시 현상하지 않는다."""
 from PIL import Image
 cache=None
 try:
  st=path.stat(); key=hashlib.sha256(f"full8q100|{rel_name(path)}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:24]
  d=DATA/"fullcache"; d.mkdir(parents=True,exist_ok=True); cache=d/f"{key}.jpg"
  if cache.is_file() and cache.stat().st_size>0:
   img=Image.open(cache); img.load(); return img.convert("RGB"),""
 except Exception: cache=None
 errs=[]
 for cmd in (["dcraw_emu","-w","-q","3","-o","1","-Z","-",str(path)],
             ["dcraw_emu","-w","-o","1","-T","-Z","-",str(path)],
             ["dcraw_emu","-o","1","-Z","-",str(path)]):
  try:
   r=subprocess.run(cmd,capture_output=True,timeout=300)
  except Exception as e:
   errs.append(f"{cmd[0]} 실행 실패: {e}"); continue
  if r.returncode==0 and len(r.stdout)>1000:
   try:
    img=Image.open(io.BytesIO(r.stdout)); img.load(); img=img.convert("RGB")
    if cache:
     try:
      tmp=cache.with_suffix(".tmp"); img.save(tmp,"JPEG",quality=100,subsampling=0); tmp.replace(cache)
     except Exception: pass
    return img,""
   except Exception as e: errs.append(f"현상 결과 해석 실패: {e}")
  else:
   tail=(r.stderr or b"").decode(errors="ignore").strip().splitlines()
   errs.append(tail[-1] if tail else f"dcraw_emu 종료코드 {r.returncode}")
 return None,"; ".join(dict.fromkeys(errs))[:300]
def source_orientation(path):
 out=run(["exiftool","-n","-s3","-s3","-s3","-Orientation",str(path)],15)
 for tok in re.findall(r"\d+",out.decode(errors="ignore")):
  if 1<=int(tok)<=8: return int(tok)
 try:
  from PIL import Image
  with Image.open(path) as im:
   o=im.getexif().get(274)
   if o and 1<=int(o)<=8: return int(o)
 except Exception: pass
 return 1
def apply_orientation(img,o):
 from PIL import Image
 m={2:Image.FLIP_LEFT_RIGHT,3:Image.ROTATE_180,4:Image.FLIP_TOP_BOTTOM,
    5:Image.TRANSPOSE,6:Image.ROTATE_270,7:Image.TRANSVERSE,8:Image.ROTATE_90}
 return img.transpose(m[o]) if o in m else img
_PL={}; _PL_LOCK=threading.Lock()
def _preview_key(path,width,st=None):
 st=st or path.stat()
 return hashlib.sha256(f"v33rot|{rel_name(path)}|{st.st_mtime_ns}|{st.st_size}|{width}".encode()).hexdigest()[:24]
def preview_cache_path(path,width):
 width=max(160,min(width,PREVIEW_MAX))
 return DATA/"previews"/f"{_preview_key(path,width)}.jpg",width
def cached_preview(path,width):
 """디스크 썸네일 캐시만 확인. 있으면 즉시 반환(생성·대기열 없음)."""
 try:
  hit,width=preview_cache_path(path,width)
  if hit.is_file() and hit.stat().st_size>0: return hit.read_bytes(),hit
 except OSError: pass
 return None,None
def make_preview(path,width,cap=None):
 width=max(160,min(width,cap or PREVIEW_MAX))
 if cap is None:
  data,_=cached_preview(path,width)
  if data: return data,"cache"
 st=path.stat(); key=_preview_key(path,width,st)
 cache=DATA/"previews"; cache.mkdir(parents=True,exist_ok=True); hit=cache/f"{key}.jpg"
 if hit.exists() and hit.stat().st_size>0: return hit.read_bytes(),"cache"
 with _PL_LOCK: lk=_PL.setdefault(key,threading.Lock())
 with lk:
  if hit.exists() and hit.stat().st_size>0: return hit.read_bytes(),"cache"
  # 큰 미리보기(1200)가 이미 캐시에 있으면 RAW를 다시 읽지 않고 거기서 축소
  if cap is None and width<1200:
   big,_=cached_preview(path,1200)
   if big:
    from PIL import Image
    img=Image.open(io.BytesIO(big)).convert("RGB"); img.thumbnail((width,width),Image.LANCZOS)
    buf=io.BytesIO(); img.save(buf,"JPEG",quality=85); data=buf.getvalue()
    tmp=hit.with_suffix(".tmp"); tmp.write_bytes(data); tmp.replace(hit)
    return data,"cache-derived"
  return _make_preview_locked(path,width,hit)
# 목록을 준 사진들의 썸네일을 뒤에서 미리 만들어 둔다(폰이 요청하기 전에).
# 한 번에 몰리지 않게 워커 2개, 큐 상한, 이미 캐시 있으면 건너뜀.
import queue as _queue
_THUMB_Q=_queue.Queue(maxsize=600); _THUMB_QUEUED=set(); _THUMB_LOCK=threading.Lock(); _THUMB_WORKERS=[False]
def _thumb_worker():
 while True:
  path=_THUMB_Q.get()
  try:
   data,_=cached_preview(path,400)
   if not data: make_preview(path,400)
  except Exception: pass
  finally:
   with _THUMB_LOCK: _THUMB_QUEUED.discard(str(path))
   _THUMB_Q.task_done()
def prewarm_thumbs(paths):
 with _THUMB_LOCK:
  if not _THUMB_WORKERS[0]:
   _THUMB_WORKERS[0]=True
   for _ in range(2): threading.Thread(target=_thumb_worker,daemon=True,name="thumb-prewarm").start()
 for path in paths:
  k=str(path)
  with _THUMB_LOCK:
   if k in _THUMB_QUEUED: continue
   _THUMB_QUEUED.add(k)
  try: _THUMB_Q.put_nowait(path)
  except _queue.Full:
   with _THUMB_LOCK: _THUMB_QUEUED.discard(k); break
def _make_preview_locked(path,width,hit):
 from PIL import Image,ImageOps
 if path.suffix.lower() in RAW_EXTS:
  src,how=raw_bytes(path)
  if not src: raise ValueError("RAW 프리뷰 생성 실패 (미지원 RAW일 수 있음)")
  img=Image.open(io.BytesIO(src))
 else: img,how=Image.open(path),"direct"
 # v31 회전: 내장 프리뷰에 방향 태그가 없거나 1로 리셋돼 있으면
 # 원본(RAW)의 Orientation을 읽어 직접 돌린다. 태그가 살아 있으면 그걸 쓴다.
 # LibRaw(dcraw) 출력은 이미 방향 적용돼 있어 건드리지 않는다.
 try: po=img.getexif().get(274)
 except Exception: po=None
 if po and 2<=int(po)<=8: img=ImageOps.exif_transpose(img)
 elif how=="embedded": img=apply_orientation(img,source_orientation(path))
 img=img.convert("RGB"); img.thumbnail((width,width),Image.LANCZOS)
 buf=io.BytesIO(); img.save(buf,"JPEG",quality=85); data=buf.getvalue(); tmp=hit.with_suffix(".tmp"); tmp.write_bytes(data); tmp.replace(hit)
 return data,how
def build_xmp(s):
 attrs=[]
 for k,(attr,lo,hi) in SLIDERS.items():
  if k not in s: continue
  try: v=float(s[k])
  except Exception: continue
  if k=="temp" and v==0: continue
  attrs.append(f'   crs:{attr}="{max(lo,min(hi,v)):g}"')
 wb="Custom" if s.get("temp") else "As Shot"
 def sf(k,d=0.0):
  try: return float(s.get(k,d))
  except Exception: return d
 cl,ct=max(0,min(.95,sf("crop_left"))),max(0,min(.95,sf("crop_top")))
 cr,cb=max(.05,min(1,sf("crop_right",1))),max(.05,min(1,sf("crop_bottom",1)))
 ang=max(-45,min(45,sf("crop_angle"))); rot=int(round(sf("rotate")))%360
 has_crop=bool(cl or ct or cr<1 or cb<1 or ang)
 attrs.append(f'   crs:HasCrop="{"True" if has_crop else "False"}"')
 if has_crop:
  attrs.append(f'   crs:CropLeft="{cl:g}" crs:CropTop="{ct:g}" crs:CropRight="{cr:g}" crs:CropBottom="{cb:g}" crs:CropAngle="{ang:g}" crs:CropConstrainToWarp="0"')
 # rotate/flip -> TIFF Orientation (1,3,6,8 / flip 2,4,5,7)
 orient={(0,0,0):1,(0,1,0):2,(180,0,0):3,(0,0,1):4,(90,1,0):5,(90,0,0):6,(270,1,0):7,(270,0,0):8}.get((rot,int(bool(sf("flip_h"))),int(bool(sf("flip_v")))),1)
 attrs.append(f'   tiff:Orientation="{orient}"')
 ex=clean_extras(s)
 if ex.get("grayscale"): attrs.append('   crs:ConvertToGrayscale="True"')
 for c in HSL_COLORS:
  d=(ex.get("hsl") or {}).get(c.lower()) or {}
  for kind,pre in (("h","HueAdjustment"),("s","SaturationAdjustment"),("l","LuminanceAdjustment")):
   if kind in d: attrs.append(f'   crs:{pre}{c}="{d[kind]:g}"')
 for z,base in (("shadow","ColorGradeShadow"),("midtone","ColorGradeMidtone"),("highlight","ColorGradeHighlight"),("global","ColorGradeGlobal")):
  d=(ex.get("color_grade") or {}).get(z)
  if d: attrs.append(f'   crs:{base}Hue="{d["hue"]:g}" crs:{base}Sat="{d["sat"]:g}" crs:{base}Lum="{d["lum"]:g}"')
 if (ex.get("grain") or {}).get("amount"):
  g=ex["grain"]; attrs.append(f'   crs:GrainAmount="{g["amount"]:g}" crs:GrainSize="{g.get("size",25):g}" crs:GrainFrequency="{g.get("freq",50):g}"')
 if (ex.get("vignette") or {}).get("amount"):
  vg=ex["vignette"]; attrs.append(f'   crs:PostCropVignetteAmount="{vg["amount"]:g}" crs:PostCropVignetteMidpoint="{vg.get("midpoint",50):g}" crs:PostCropVignetteFeather="{vg.get("feather",50):g}"')
 masks=clean_masks(s.get("masks"))
 if masks:
  enc=base64.b64encode(json.dumps(masks).encode()).decode()
  attrs.append(f'   lc:Masks="{enc}"')
 if ex.get("calibration"):
  for k,attr in (("shadow_tint","ShadowTint"),("red_hue","RedHue"),("red_sat","RedSaturation"),
                 ("green_hue","GreenHue"),("green_sat","GreenSaturation"),
                 ("blue_hue","BlueHue"),("blue_sat","BlueSaturation")):
   if k in ex["calibration"]: attrs.append(f'   crs:{attr}="{ex["calibration"][k]:g}"')
 curve_xml=""
 for ch,tag in (("r","ToneCurvePV2012Red"),("g","ToneCurvePV2012Green"),("b","ToneCurvePV2012Blue")):
  cp=(ex.get("rgb_curves") or {}).get(ch)
  if cp:
   lis="".join(f"<rdf:li>{int(a)}, {int(b)}</rdf:li>" for a,b in cp)
   curve_xml+=f"\n   <crs:{tag}><rdf:Seq>{lis}</rdf:Seq></crs:{tag}>"
 if ex.get("tone_curve"):
  lis="".join(f"<rdf:li>{int(a)}, {int(b)}</rdf:li>" for a,b in ex["tone_curve"])
  curve_xml+=f"\n   <crs:ToneCurvePV2012><rdf:Seq>{lis}</rdf:Seq></crs:ToneCurvePV2012>"
 return ('<x:xmpmeta xmlns:x="adobe:ns:meta/" x:xmptk="LightCraft NAS Gateway v33">\n'
 ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
 '  <rdf:Description rdf:about="" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" xmlns:tiff="http://ns.adobe.com/tiff/1.0/" xmlns:lc="http://lightcraft.local/masks/1.0/"\n'
 f'   crs:Version="15.0" crs:ProcessVersion="11.0" crs:WhiteBalance="{wb}"\n'
 +"\n".join(attrs)+'>'+curve_xml+'\n  </rdf:Description>\n </rdf:RDF>\n</x:xmpmeta>\n')
# ---- v32: 라이트룸 프리셋 파서 전면 확장 ----
# 실제 LR 프리셋은 기본 슬라이더만이 아니라 톤커브/HSL/컬러그레이딩/그레인/
# 비네팅/흑백전환으로 이뤄진 경우가 많아서, 그걸 버리면 "안 먹는" 것처럼 보인다.
HSL_COLORS=["Red","Orange","Yellow","Green","Aqua","Blue","Purple","Magenta"]
EXTRA_KEYS=("tone_curve","rgb_curves","hsl","color_grade","grain","vignette","parametric","grayscale","calibration")
def _xmp_val(text,attr):
 """속성(접두사 무관)/요소/.lrtemplate(Key = 값) 세 형식을 모두 읽는다."""
 m=(re.search(rf'(?<![\w.-])(?:[\w.-]+:)?{attr}\s*=\s*"([+-]?[\d.]+(?:[eE][+-]?\d+)?)"',text)
    or re.search(rf"(?<![\w.-])(?:[\w.-]+:)?{attr}\s*=\s*'([+-]?[\d.]+(?:[eE][+-]?\d+)?)'",text)
    or re.search(rf'<(?:[\w.-]+:)?{attr}>\s*([+-]?[\d.]+(?:[eE][+-]?\d+)?)\s*</(?:[\w.-]+:)?{attr}>',text)
    or re.search(rf'(?<![\w:]){attr}\s*=\s*([+-]?[\d.]+(?:[eE][+-]?\d+)?)',text))
 return float(m.group(1)) if m else None
def _xmp_str(text,attr):
 m=(re.search(rf'(?<![\w.-])(?:[\w.-]+:)?{attr}\s*=\s*"([^"]*)"',text)
    or re.search(rf"<(?:[\w.-]+:)?{attr}>\s*(?:<rdf:Alt>\s*<rdf:li[^>]*>)?([^<]+)",text)
    or re.search(rf'(?<![\w:]){attr}\s*=\s*"([^"]*)"',text))
 return m.group(1).strip() if m else None
def parse_preset_name(text):
 m=re.search(r'<(?:[\w.-]+:)?Name>\s*<rdf:Alt>\s*<rdf:li[^>]*>([^<]+)</rdf:li>',text)
 if m: return m.group(1).strip()[:40]
 return None
def _curve_points(text,tags=("ToneCurvePV2012","ToneCurve")):
 # <crs:ToneCurvePV2012><rdf:Seq><rdf:li>0, 0</rdf:li>... 형태
 for tag in tags:
  m=re.search(rf'<(?:[\w.-]+:)?{tag}>(.*?)</(?:[\w.-]+:)?{tag}>',text,re.S)
  if m:
   pts=[]
   for a,b in re.findall(r'(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)',m.group(1)):
    pts.append([max(0,min(255,float(a))),max(0,min(255,float(b)))])
   if len(pts)>=2: return sorted(pts)
  # .lrtemplate: ToneCurve = { 0, 0, 32, 22, ... }
  m=re.search(rf'(?<![\w:]){tag}\s*=\s*\{{([^}}]*)\}}',text)
  if m:
   nums=[float(x) for x in re.findall(r'[+-]?[\d.]+',m.group(1))]
   if len(nums)>=4:
    return sorted([[max(0,min(255,nums[i])),max(0,min(255,nums[i+1]))] for i in range(0,len(nums)-1,2)])
 return None
def parse_xmp(text):
 if not isinstance(text,str): return {}
 # UTF-16으로 잘못 디코딩된 경우의 널 문자 제거
 text=text.replace("\x00","")
 # v33: crs:Look 중첩이 있으면 그 안 값이 실제 룩이다. 바깥 0값이 먼저
 # 잡혀 룩을 덮는 일이 없게 Look 블록을 먼저 파싱하고 바깥은 빈칸만 채운다.
 lm=re.search(r'<(?:[\w.-]+:)?Look>(.*?)</(?:[\w.-]+:)?Look>',text,re.S)
 if lm:
  inner=parse_xmp(lm.group(1))
  outer=parse_xmp(text[:lm.start()]+text[lm.end():])
  outer.update(inner)
  return outer
 out={}
 for k,(attr,lo,hi) in SLIDERS.items():
  v=_xmp_val(text,attr)
  if v is not None: out[k]=max(lo,min(hi,v))
 # 옛 프로세스버전(PV2010 이하) 이름 매핑 — 2012 값이 있으면 그쪽 우선
 old=[("Exposure","exposure",lambda v:v),("Contrast","contrast",lambda v:v),
      ("Clarity","clarity",lambda v:v),("FillLight","shadows",lambda v:v),
      ("Recovery","highlights",lambda v:-v),("Blacks","blacks",lambda v:-(v-5)),
      ("Brightness","exposure",lambda v:(v-50)/100.0)]
 for attr,k,fn in old:
  if k in out: continue
  v=_xmp_val(text,attr)
  if v is not None:
   lo,hi=SLIDERS[k][1],SLIDERS[k][2]
   out[k]=max(lo,min(hi,fn(v)))
 if str(_xmp_str(text,"ConvertToGrayscale") or "").lower() in ("true","1"):
  out["grayscale"]=1; out["saturation"]=-100; out["vibrance"]=-100
 pts=_curve_points(text)
 if pts and pts!=[[0,0],[255,255]]: out["tone_curve"]=pts
 # v33: RGB 채널별 커브 (필름 프리셋이 많이 씀)
 rgb={}
 for ch,tags in (("r",("ToneCurvePV2012Red","ToneCurveRed")),
                 ("g",("ToneCurvePV2012Green","ToneCurveGreen")),
                 ("b",("ToneCurvePV2012Blue","ToneCurveBlue"))):
  cp=_curve_points(text,tags)
  if cp and cp!=[[0,0],[255,255]]: rgb[ch]=cp
 if rgb: out["rgb_curves"]=rgb
 # v33: 카메라 캘리브레이션 (ShadowTint + R/G/B Hue·Saturation)
 cal={}
 for k,attr in (("shadow_tint","ShadowTint"),("red_hue","RedHue"),("red_sat","RedSaturation"),
                ("green_hue","GreenHue"),("green_sat","GreenSaturation"),
                ("blue_hue","BlueHue"),("blue_sat","BlueSaturation")):
  v=_xmp_val(text,attr)
  if v: cal[k]=max(-100,min(100,v))
 if cal: out["calibration"]=cal
 # v33: WhiteBalance가 As Shot/Auto면 Temperature·Tint는 촬영값 기록일 뿐
 # 프리셋이 강제하는 값이 아니다. 적용하면 색온도가 엉뚱하게 바뀐다.
 wb=str(_xmp_str(text,"WhiteBalance") or "").strip().lower()
 if wb in ("as shot","auto","daylight","cloudy","shade","tungsten","fluorescent","flash"):
  out.pop("temp",None); out.pop("tint",None)
 hsl={}
 for c in HSL_COLORS:
  d={}
  for kind,pre in (("h","HueAdjustment"),("s","SaturationAdjustment"),("l","LuminanceAdjustment")):
   v=_xmp_val(text,pre+c)
   if v: d[kind]=max(-100,min(100,v))
  if d: hsl[c.lower()]=d
 if hsl: out["hsl"]=hsl
 cg={}
 for zone,names in (("shadow",("ColorGradeShadow","SplitToningShadow")),
                    ("midtone",("ColorGradeMidtone",)),
                    ("highlight",("ColorGradeHighlight","SplitToningHighlight")),
                    ("global",("ColorGradeGlobal",))):
  for base in names:
   hue=_xmp_val(text,base+"Hue"); sat=_xmp_val(text,base+"Sat")
   if sat is None: sat=_xmp_val(text,base+"Saturation")
   lum=_xmp_val(text,base+"Lum")
   if sat:
    cg[zone]={"hue":(hue or 0)%360,"sat":max(0,min(100,sat)),"lum":max(-100,min(100,lum or 0))}
    break
 bal=_xmp_val(text,"ColorGradeBlending")
 if bal is None: bal=_xmp_val(text,"SplitToningBalance")
 if cg:
  if bal is not None: cg["balance"]=max(-100,min(100,bal))
  out["color_grade"]=cg
 ga=_xmp_val(text,"GrainAmount")
 if ga:
  out["grain"]={"amount":max(0,min(100,ga)),
                "size":max(0,min(100,_xmp_val(text,"GrainSize") or 25)),
                "freq":max(0,min(100,_xmp_val(text,"GrainFrequency") or 50))}
 va=_xmp_val(text,"PostCropVignetteAmount")
 if va:
  out["vignette"]={"amount":max(-100,min(100,va)),
                   "midpoint":max(0,min(100,_xmp_val(text,"PostCropVignetteMidpoint") or 50)),
                   "feather":max(0,min(100,_xmp_val(text,"PostCropVignetteFeather") or 50))}
 par={}
 for k,attr in (("shadows","ParametricShadows"),("darks","ParametricDarks"),
                ("lights","ParametricLights"),("highlights","ParametricHighlights")):
  v=_xmp_val(text,attr)
  if v: par[k]=max(-100,min(100,v))
 if par: out["parametric"]=par
 for k,attr in (("crop_left","CropLeft"),("crop_top","CropTop"),("crop_right","CropRight"),("crop_bottom","CropBottom"),("crop_angle","CropAngle")):
  v=_xmp_val(text,attr)
  if v is not None: out[k]=v
 m=re.search(r'(?:[\w.-]+:)?Orientation\s*=\s*"(\d+)"',text)
 mm=re.search(r'(?:[\w.-]+:)?Masks\s*=\s*"([A-Za-z0-9+/=]+)"',text)
 if mm:
  try: out["masks"]=clean_masks(json.loads(base64.b64decode(mm.group(1))))
  except Exception: pass
 if m:
  o=int(m.group(1)); out["rotate"],out["flip_h"],out["flip_v"]={1:(0,0,0),2:(0,1,0),3:(180,0,0),4:(0,0,1),5:(90,1,0),6:(90,0,0),7:(270,1,0),8:(270,0,0)}.get(o,(0,0,0))
 return out
def clean_extras(s):
 """프리셋 확장값(커브/HSL/그레이딩/그레인/비네팅) 검증."""
 out={}
 if not isinstance(s,dict): return out
 tc=s.get("tone_curve")
 if isinstance(tc,list) and len(tc)>=2:
  pts=[]
  for p in tc[:32]:
   try: pts.append([max(0,min(255,float(p[0]))),max(0,min(255,float(p[1])))])
   except Exception: pass
  if len(pts)>=2: out["tone_curve"]=sorted(pts)
 if isinstance(s.get("hsl"),dict):
  hsl={}
  for c in HSL_COLORS:
   d=s["hsl"].get(c.lower())
   if isinstance(d,dict):
    dd={k:max(-100,min(100,float(d[k]))) for k in ("h","s","l") if k in d and _isnum(d[k])}
    dd={k:v for k,v in dd.items() if v}
    if dd: hsl[c.lower()]=dd
  if hsl: out["hsl"]=hsl
 if isinstance(s.get("color_grade"),dict):
  cg={}
  for z in ("shadow","midtone","highlight","global"):
   d=s["color_grade"].get(z)
   if isinstance(d,dict) and _isnum(d.get("sat")) and float(d["sat"]):
    cg[z]={"hue":float(d.get("hue",0))%360,"sat":max(0,min(100,float(d["sat"]))),
           "lum":max(-100,min(100,float(d.get("lum",0)) if _isnum(d.get("lum")) else 0))}
  if cg:
   if _isnum(s["color_grade"].get("balance")): cg["balance"]=max(-100,min(100,float(s["color_grade"]["balance"])))
   out["color_grade"]=cg
 for key,fields in (("grain",("amount","size","freq")),("vignette",("amount","midpoint","feather"))):
  d=s.get(key)
  if isinstance(d,dict) and _isnum(d.get("amount")) and float(d["amount"]):
   out[key]={f:(max(-100,min(100,float(d[f]))) if f=="amount" else max(0,min(100,float(d[f]))))
             for f in fields if _isnum(d.get(f))}
 if isinstance(s.get("parametric"),dict):
  par={k:max(-100,min(100,float(s["parametric"][k]))) for k in ("shadows","darks","lights","highlights")
       if _isnum(s["parametric"].get(k)) and float(s["parametric"][k])}
  if par: out["parametric"]=par
 if isinstance(s.get("rgb_curves"),dict):
  rgb={}
  for ch in ("r","g","b"):
   tc=s["rgb_curves"].get(ch)
   if isinstance(tc,list) and len(tc)>=2:
    pts=[]
    for p in tc[:32]:
     try: pts.append([max(0,min(255,float(p[0]))),max(0,min(255,float(p[1])))])
     except Exception: pass
    if len(pts)>=2: rgb[ch]=sorted(pts)
  if rgb: out["rgb_curves"]=rgb
 if isinstance(s.get("calibration"),dict):
  cal={k:max(-100,min(100,float(s["calibration"][k])))
       for k in ("shadow_tint","red_hue","red_sat","green_hue","green_sat","blue_hue","blue_sat")
       if _isnum(s["calibration"].get(k)) and float(s["calibration"][k])}
  if cal: out["calibration"]=cal
 if s.get("grayscale"): out["grayscale"]=1
 return out
def _isnum(v):
 try: return v is not None and math.isfinite(float(v))
 except Exception: return False
def recover_settings(s):
 """빛 슬라이더 6개가 전부 최대면 옛 버전 버그로 자동저장된 값으로 보고 0으로 되돌린다."""
 light={"exposure":5,"contrast":100,"highlights":100,"shadows":100,"whites":100,"blacks":100}
 five=["contrast","highlights","shadows","whites","blacks"]
 def _n(k):
  try: return float(s.get(k))
  except Exception: return 0
 if sum(1 for k in five if _n(k)>=99)>=3:
  s=dict(s)
  for k in light: s[k]=0
  s["_recovered"]=1
 return s
BUILTIN_PRESETS=[
 {"id":"builtin-clear","name":"선명하게","builtin":True,"source":"builtin","settings":{"contrast":18,"clarity":25,"texture":15,"vibrance":15,"sharpness":70}},
 {"id":"builtin-warm","name":"따뜻하게","builtin":True,"source":"builtin","settings":{"temp":5200,"tint":5,"vibrance":12,"highlights":-15}},
 {"id":"builtin-cool","name":"차갑게","builtin":True,"source":"builtin","settings":{"temp":8200,"tint":-5,"contrast":10,"saturation":-5}},
 {"id":"builtin-bw","name":"흑백","builtin":True,"source":"builtin","settings":{"saturation":-100,"vibrance":-100,"contrast":25,"clarity":20,"blacks":-20,"whites":15}},
 {"id":"builtin-portrait","name":"인물 부드럽게","builtin":True,"source":"builtin","settings":{"exposure":0.25,"contrast":-10,"highlights":-25,"shadows":25,"texture":-20,"clarity":-10,"vibrance":10,"sharpness":35}},
 {"id":"builtin-landscape","name":"풍경","builtin":True,"source":"builtin","settings":{"contrast":20,"highlights":-35,"shadows":20,"vibrance":30,"clarity":20,"dehaze":15,"sharpness":80}},
 {"id":"builtin-mood","name":"어둡게 분위기","builtin":True,"source":"builtin","settings":{"exposure":-0.6,"contrast":25,"highlights":-30,"blacks":-30,"saturation":-15,"vibrance":-10}},
 {"id":"builtin-bright","name":"밝게","builtin":True,"source":"builtin","settings":{"exposure":0.7,"shadows":35,"whites":15,"contrast":-5,"vibrance":10}},
]
def clean_preset_settings(s):
 """프리셋은 보정 슬라이더만. 자르기/회전은 사진마다 달라서 제외."""
 out={}
 if not isinstance(s,dict): return out
 for k,(attr,lo,hi) in SLIDERS.items():
  if k in s:
   try:
    v=float(s[k])
    if k=="temp" and v==0: continue
    out[k]=max(lo,min(hi,v))
   except Exception: pass
 out.update(clean_extras(s))
 return out
# v43: 폴더 목록 캐시 먼저 읽기.
# 전에는 메모리 캐시 120초가 만료될 때마다 21만 장 재스캔이 요청을 막았다.
# 이제 인덱스를 DATA에 저장해 재시작해도 디스크 캐시부터 즉시 주고,
# 오래됐으면 뒤에서만 다시 스캔한다(stale-while-revalidate). 요청은 스캔을 기다리지 않는다.
_PC={"t":0,"files":[],"scan_ms":0,"source":"none","refreshing":False}
_PC_LOCK=threading.Lock(); _SCAN_LOCK=threading.Lock()
_SKIP={"@eadir","#recycle",".git","__macosx"}
_META={}        # str(path) -> (상대경로, mtime, 촬영시각 ts)  stat/resolve 반복 제거
_XMP_MTIME={}   # 소문자 stem 경로 -> xmp mtime (편집일 정렬용)
_INDEX_FILE=DATA/"photo-index-v1.json"
_INDEX_TTL=max(60,int(os.environ.get("INDEX_REFRESH_SEC","600")))
_index_loaded=False
def _dt_from_name(name,mtime):
 """Shooting-ish time: filename date pattern first, else file mtime (local)."""
 dt=None
 m=re.search(r'(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[ _T.-]?(\d{2})[-_.:]?(\d{2})[-_.:]?(\d{2})',name)
 if m:
  try: dt=datetime.datetime(*[int(x) for x in m.groups()])
  except ValueError: dt=None
 if dt is None:
  m=re.search(r'(20\d{2})[-_.](\d{2})[-_.](\d{2})',name) or re.search(r'(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)',name)
  if m:
   base=datetime.datetime.fromtimestamp(mtime)
   try: dt=datetime.datetime(int(m.group(1)),int(m.group(2)),int(m.group(3)),base.hour,base.minute,base.second)
   except ValueError: dt=None
 return dt or datetime.datetime.fromtimestamp(mtime)
def rel_fast(f):
 m=_META.get(str(f))
 return m[0] if m else rel_name(f)
def _set_index(files,meta,xmp,t,scan_ms,source):
 global _META,_XMP_MTIME
 with _PC_LOCK:
  _META,_XMP_MTIME=meta,xmp
  _PC.update(t=t,files=files,scan_ms=scan_ms,source=source)
 _FOLDER_CACHE.clear()
def _load_disk_index():
 """저장된 인덱스가 있으면 먼저 읽어 즉시 쓴다. 성공하면 True."""
 global _index_loaded
 if _index_loaded: return bool(_PC["files"])
 _index_loaded=True
 try:
  d=json.loads(_INDEX_FILE.read_text())
  files=[]; meta={}
  for rel,mtime,dt_ts in d["files"]:
   if not rel or rel.startswith("/") or ".." in Path(rel).parts: continue
   f=PHOTOS/rel; files.append(f); meta[str(f)]=(rel,float(mtime),float(dt_ts))
  if not files: return False
  xmp={str(k):float(v) for k,v in d.get("xmp",[])}
  _set_index(files,meta,xmp,float(d.get("saved_at",0)),int(d.get("scan_ms",0)),"disk")
  return True
 except Exception:
  return False
def _save_disk_index(files,meta,xmp,t,scan_ms):
 try:
  DATA.mkdir(parents=True,exist_ok=True)
  rows=[[meta[str(f)][0],meta[str(f)][1],meta[str(f)][2]] for f in files]
  tmp=_INDEX_FILE.with_suffix(".tmp")
  tmp.write_text(json.dumps({"saved_at":t,"scan_ms":scan_ms,"files":rows,
   "xmp":[[k,v] for k,v in xmp.items()]},ensure_ascii=False,separators=(",",":")))
  tmp.replace(_INDEX_FILE)
 except Exception:
  pass
def _scan_photos():
 """전체 스캔. 상대경로·mtime·촬영시각을 한 번에 모아 인덱스로 저장한다."""
 t0=time.time(); rows=[]; xmp={}
 stack=[(PHOTOS,"")] if PHOTOS.exists() else []
 while stack:
  cur,rel_dir=stack.pop()
  try: entries=list(os.scandir(cur))
  except OSError: continue
  for e in entries:
   try:
    if e.is_dir(follow_symlinks=False):
     if e.name.lower() not in _SKIP and not e.name.startswith(".") and not e.name.startswith("@"):
      stack.append((Path(e.path),f"{rel_dir}/{e.name}" if rel_dir else e.name))
    elif e.is_file(follow_symlinks=False) and not e.name.startswith("."):
     suf=Path(e.name).suffix.lower()
     if suf==".xmp":
      xmp[str(Path(e.path).with_suffix("")).lower()]=e.stat(follow_symlinks=False).st_mtime
     elif not e.name.upper().startswith("SYNOPHOTO") and suf in IMG_EXTS:
      mt=e.stat(follow_symlinks=False).st_mtime
      rel=f"{rel_dir}/{e.name}" if rel_dir else e.name
      rows.append((Path(e.path),rel,mt,_dt_from_name(e.name,mt).timestamp()))
   except OSError: continue
 if not rows and _PC["files"]:
  # 사진 폴더가 잠깐 안 보인다고 좋은 캐시를 빈 목록으로 덮지 않는다
  return _PC["files"]
 rows.sort(key=lambda r:(r[3],r[1].lower()),reverse=True)
 files=[r[0] for r in rows]; meta={str(r[0]):(r[1],r[2],r[3]) for r in rows}
 scan_ms=int((time.time()-t0)*1000); now=time.time()
 _set_index(files,meta,xmp,now,scan_ms,"scan")
 _save_disk_index(files,meta,xmp,now,scan_ms)
 return files
def _refresh_async():
 with _PC_LOCK:
  if _PC["refreshing"]: return False
  _PC["refreshing"]=True
 def job():
  try:
   with _SCAN_LOCK: _scan_photos()
  except Exception: pass
  finally:
   with _PC_LOCK: _PC["refreshing"]=False
 threading.Thread(target=job,daemon=True,name="index-refresh").start()
 return True
def index_info():
 age=int(time.time()-_PC["t"]) if _PC["t"] else None
 return {"index_source":_PC["source"],"index_age_sec":age,
  "index_refreshing":bool(_PC["refreshing"]),"index_cached":_PC["source"] in ("disk","scan")}
def photo_files(force_refresh=False):
 """캐시가 있으면 무조건 먼저 반환. 오래됐거나 강제면 뒤에서만 갱신."""
 if not _PC["files"]: _load_disk_index()
 if _PC["files"]:
  if force_refresh or time.time()-_PC["t"]>_INDEX_TTL: _refresh_async()
  return _PC["files"]
 # 캐시가 아예 없을 때만(최초 1회) 스캔을 기다린다. 동시 요청은 한 스캔을 공유.
 with _SCAN_LOCK:
  if _PC["files"]: return _PC["files"]
  _load_disk_index()
  if _PC["files"]: return _PC["files"]
  return _scan_photos()
_DT_CACHE={}
def photo_dt(f):
 m=_META.get(str(f))
 if m: return datetime.datetime.fromtimestamp(m[2])
 try: st=f.stat()
 except OSError: return datetime.datetime.min
 key=(str(f),st.st_mtime_ns)
 if key in _DT_CACHE: return _DT_CACHE[key]
 dt=_dt_from_name(f.name,st.st_mtime)
 if len(_DT_CACHE)>20000: _DT_CACHE.clear()
 _DT_CACHE[key]=dt; return dt
def group_key(dt,group):
 if group=="hour": return dt.strftime("%Y-%m-%d %H")
 if group=="day": return dt.strftime("%Y-%m-%d")
 if group=="month": return dt.strftime("%Y-%m")
 if group=="year": return dt.strftime("%Y")
 return ""
def group_label(key,group):
 if group=="hour": return key[:10]+" "+key[11:]+"시"
 if group=="month": return key[:4]+"년 "+str(int(key[5:]))+"월"
 if group=="year": return key+"년"
 return key
def folder_key(f):
 d=str(Path(rel_fast(f)).parent)
 return d if d else "."
def file_group_key(f,group):
 return folder_key(f) if group=="folder" else group_key(photo_dt(f),group)
def file_group_label(key,group):
 if group=="folder": return "최상위 폴더" if key=="." else key
 return group_label(key,group)
SORTS=("recent","old","name_asc","name_desc","edited_recent","edited_old")
def edited_dt(f):
 m=_META.get(str(f))
 if m:
  return datetime.datetime.fromtimestamp(max(m[1],_XMP_MTIME.get(str(f.with_suffix("")).lower(),0)))
 try: mt=f.stat().st_mtime
 except OSError: mt=0
 side=f.with_suffix(".xmp")
 try:
  if side.exists(): mt=max(mt,side.stat().st_mtime)
 except OSError: pass
 return datetime.datetime.fromtimestamp(mt)
def search_match(f,tokens):
 if not tokens: return True
 dt=photo_dt(f)
 hay=(rel_fast(f)+" "+dt.strftime("%Y-%m-%d %H:%M %Y-%m %Y")+" "
      +f"{dt.year}년 {dt.month}월 {dt.day}일 {dt.hour}시 {dt.year}년{dt.month}월").lower()
 return all(t in hay for t in tokens)
def _natural_key(f):
 # 이름 정렬: IMG_2 < IMG_10 이 되게 숫자 구간은 숫자로 비교. 전체 경로 기준이라 폴더 순서도 포함.
 parts=re.split(r"(\d+)",str(f).lower())
 return tuple(int(p) if p.isdigit() else p for p in parts)
def sort_files(files,sort):
 """전체 목록 기준 정렬(페이지 자르기 전). 캐시된 원본 목록은 건드리지 않음.
 날짜 기준은 photo_dt 규칙 그대로: 파일명 날짜 우선, 없으면 수정시간."""
 if sort=="old":
  return sorted(files,key=lambda f:((_META.get(str(f)) or (0,0,photo_dt(f).timestamp()))[2],str(f).lower()))
 if sort=="name_asc":
  return sorted(files,key=lambda f:(_natural_key(f),str(f).lower()))
 if sort=="edited_recent":
  return sorted(files,key=lambda f:(edited_dt(f),str(f).lower()),reverse=True)
 if sort=="edited_old":
  return sorted(files,key=lambda f:(edited_dt(f),str(f).lower()))
 if sort=="name_desc":
  return sorted(files,key=lambda f:(_natural_key(f),str(f).lower()),reverse=True)
 return sorted(files,key=lambda f:((_META.get(str(f)) or (0,0,photo_dt(f).timestamp()))[2],str(f).lower()),reverse=True)  # recent(기본)
FOLDER_SORTS=("name_asc","name_desc","time_desc","time_asc","mtime_desc","mtime_asc")
_FOLDER_CACHE={}
def folder_stats(files,cache_key):
 """폴더별 집계: 장수, 폴더 안 최신 촬영시간(photo_dt), 최신 파일 수정시간.
 사진은 안 불러오고 목록만 줄 때 쓴다. 스캔 캐시 주기 안에서 재사용."""
 hit=_FOLDER_CACHE.get(cache_key)
 if hit is not None: return [dict(x) for x in hit]
 agg={}
 for f in files:
  k=folder_key(f); a=agg.get(k)
  if a is None: a=agg[k]={"key":k,"label":file_group_label(k,"folder"),"count":0,"latest_ts":0.0,"modified_ts":0.0}
  a["count"]+=1
  m=_META.get(str(f))
  if m:
   a["latest_ts"]=max(a["latest_ts"],m[2]); a["modified_ts"]=max(a["modified_ts"],m[1])
  else:
   try: a["latest_ts"]=max(a["latest_ts"],photo_dt(f).timestamp())
   except Exception: pass
   try: a["modified_ts"]=max(a["modified_ts"],f.stat().st_mtime)
   except OSError: pass
 out=list(agg.values())
 if len(_FOLDER_CACHE)>8: _FOLDER_CACHE.clear()
 _FOLDER_CACHE[cache_key]=[dict(x) for x in out]
 return out
def sort_folders(stats,fsort):
 if fsort=="name_asc": return sorted(stats,key=lambda a:(_natural_key(Path(a["label"])),a["label"].lower()))
 if fsort=="name_desc": return sorted(stats,key=lambda a:(_natural_key(Path(a["label"])),a["label"].lower()),reverse=True)
 if fsort=="time_asc": return sorted(stats,key=lambda a:(a["latest_ts"],a["key"].lower()))
 if fsort=="mtime_asc": return sorted(stats,key=lambda a:(a["modified_ts"],a["key"].lower()))
 if fsort=="time_desc": return sorted(stats,key=lambda a:(a["latest_ts"],a["key"].lower()),reverse=True)
 return sorted(stats,key=lambda a:(a["modified_ts"],a["key"].lower()),reverse=True)  # mtime_desc 기본
def _f(settings,k,d=0.0):
 try: return float(settings.get(k,d))
 except Exception: return d
def apply_geometry(img,settings):
 from PIL import Image
 rot=int(round(_f(settings,"rotate")))%360
 if rot==90: img=img.transpose(Image.ROTATE_270)  # 시계방향 90
 elif rot==180: img=img.transpose(Image.ROTATE_180)
 elif rot==270: img=img.transpose(Image.ROTATE_90)
 if _f(settings,"flip_h"): img=img.transpose(Image.FLIP_LEFT_RIGHT)
 if _f(settings,"flip_v"): img=img.transpose(Image.FLIP_TOP_BOTTOM)
 angle=max(-45,min(45,_f(settings,"crop_angle")))
 if angle:
  W0,H0=img.size
  img=img.rotate(-angle,resample=Image.BICUBIC,expand=True,fillcolor=(0,0,0))
  # 검은 모서리 제거: 같은 비율의 최대 내접 직사각형으로 자동 자름
  a=math.radians(abs(angle)); ca,sa=math.cos(a),math.sin(a)
  sc=min(W0/(W0*ca+H0*sa),H0/(W0*sa+H0*ca))*0.999
  iw,ih=max(1,int(W0*sc)),max(1,int(H0*sc)); W1,H1=img.size
  x0,y0=(W1-iw)//2,(H1-ih)//2; img=img.crop((x0,y0,x0+iw,y0+ih))
 l=max(0,min(0.95,_f(settings,"crop_left",0))); tp=max(0,min(0.95,_f(settings,"crop_top",0)))
 r=max(0.05,min(1,_f(settings,"crop_right",1))); b=max(0.05,min(1,_f(settings,"crop_bottom",1)))
 if r-l<0.05: r=min(1,l+0.05)
 if b-tp<0.05: b=min(1,tp+0.05)
 W,H=img.size
 box=(int(l*W),int(tp*H),max(int(l*W)+1,int(r*W)),max(int(tp*H)+1,int(b*H)))
 if box!=(0,0,W,H): img=img.crop(box)
 return img
MASK_KEYS=("exposure","contrast","highlights","shadows","whites","blacks","temp","tint","saturation","vibrance","clarity","texture","dehaze","sharpness")
def clean_masks(raw):
 out=[]
 if not isinstance(raw,list): return out
 for m in raw[:10]:
  if not isinstance(m,dict) or m.get("type") not in ("brush","linear","radial"): continue
  def f(k,d=0.0):
   try: return float(m.get(k,d))
   except Exception: return d
  mm={"type":m["type"],"invert":bool(m.get("invert")),"feather":max(0,min(100,f("feather",50)))}
  for k in MASK_KEYS:
   if k in m:
    try: mm[k]=float(m[k])
    except Exception: pass
  if m["type"]=="linear":
   mm.update(x1=max(0,min(1,f("x1",.5))),y1=max(0,min(1,f("y1",0))),x2=max(0,min(1,f("x2",.5))),y2=max(0,min(1,f("y2",1))))
  elif m["type"]=="radial":
   mm.update(cx=max(0,min(1,f("cx",.5))),cy=max(0,min(1,f("cy",.5))),rx=max(.01,min(1,f("rx",.3))),ry=max(.01,min(1,f("ry",.3))))
  else:
   strokes=[]; total=0
   for st in (m.get("strokes") or [])[:200]:
    if not isinstance(st,dict): continue
    pts=[]
    for p in (st.get("pts") or []):
     if total>=6000: break
     try: pts.append([max(0,min(1,float(p[0]))),max(0,min(1,float(p[1])))]); total+=1
     except Exception: pass
    if pts:
     try: sz=max(.005,min(.5,float(st.get("size",.08))))
     except Exception: sz=.08
     strokes.append({"pts":pts,"size":sz,"erase":bool(st.get("erase"))})
   if not strokes: continue
   mm["strokes"]=strokes
  out.append(mm)
 return out
def mask_alpha(m,size):
 """마스크 알파(L) 생성. 작은 캔버스에 그려 확대 — 페더가 있어 품질 차이 없음."""
 from PIL import Image,ImageDraw,ImageFilter,ImageOps
 W,H=size; sc=min(1,800/max(W,H)); w,h=max(2,int(W*sc)),max(2,int(H*sc))
 a=Image.new("L",(w,h),0); d=ImageDraw.Draw(a)
 if m["type"]=="radial":
  cx,cy,rx,ry=m["cx"]*w,m["cy"]*h,m["rx"]*w,m["ry"]*h
  d.ellipse([cx-rx,cy-ry,cx+rx,cy+ry],fill=255)
 elif m["type"]=="linear":
  x1,y1,x2,y2=m["x1"]*w,m["y1"]*h,m["x2"]*w,m["y2"]*h
  dx,dy=x2-x1,y2-y1; den=dx*dx+dy*dy or 1
  px=a.load()
  for yy in range(h):
   base=(yy-y1)*dy
   for xx in range(w):
    t=((xx-x1)*dx+base)/den
    px[xx,yy]=0 if t<=0 else 255 if t>=1 else int(t*255)
 else:
  for st in m["strokes"]:
   fill=0 if st["erase"] else 255; r=max(1,st["size"]*w/2)
   pts=[(x*w,y*h) for x,y in st["pts"]]
   if len(pts)>1: d.line(pts,fill=fill,width=max(1,int(r*2)),joint="curve")
   for (x,y) in pts[::max(1,len(pts)//200)]+[pts[-1]]:
    d.ellipse([x-r,y-r,x+r,y+r],fill=fill)
 feather=m.get("feather",50)/100
 if feather>0:
  rad=feather*min(w,h)*(0.10 if m["type"]!="linear" else 0.02)
  if rad>=0.5: a=a.filter(ImageFilter.GaussianBlur(rad))
 if m.get("invert"): a=ImageOps.invert(a)
 return a.resize((W,H),Image.BILINEAR) if (w,h)!=(W,H) else a
def apply_sliders(img,settings,sharp_default=40):
 from PIL import Image,ImageEnhance,ImageFilter
 def v(k,d=0.0):
  try: return float(settings.get(k,d))
  except Exception: return d
 exp,con=v("exposure"),v("contrast")/100; hi,sh=v("highlights")/100,v("shadows")/100
 wh,bl=v("whites")/100,v("blacks")/100
 if exp or con or hi or sh or wh or bl:
  lut=[]
  for i in range(256):
   x=i/255; x=min(1,max(0,x*(2**(exp*0.7))))
   x=min(1,max(0,(x-0.5)*(1+con*0.6)+0.5))
   x+=sh*0.25*(1-x)**2 + hi*0.25*x**2 + wh*0.12*x**3 - bl*0.12*(1-x)**3
   lut.append(int(min(1,max(0,x))*255))
  img=img.point(lut*3)
 temp,tint=v("temp"),v("tint")
 if temp:
  warm=max(-1,min(1,(6500-temp)/4000)); r,g,b=img.split()
  r=r.point(lambda i:min(255,int(i*(1+warm*0.18)))); b=b.point(lambda i:min(255,int(i*(1-warm*0.18))))
  img=Image.merge("RGB",(r,g,b))
 if tint:
  r,g,b=img.split(); f=1-tint/600
  g=g.point(lambda i:min(255,int(i*f))); img=Image.merge("RGB",(r,g,b))
 sat=1+(v("saturation")+v("vibrance")*0.6)/100
 if sat!=1: img=ImageEnhance.Color(img).enhance(max(0,sat))
 clarity=v("clarity")+v("texture")*0.5+v("dehaze")*0.5
 if clarity:
  img=ImageEnhance.Contrast(img).enhance(1+clarity/400)
  img=img.filter(ImageFilter.UnsharpMask(radius=2,percent=int(abs(clarity)),threshold=2))
 lum=v("luminance_smoothing")
 if lum:
  from PIL import Image as _Im
  img=_Im.blend(img,img.filter(ImageFilter.GaussianBlur(radius=1+lum/25)),min(0.85,lum/120))
 sharp=v("sharpness",sharp_default)
 if sharp: img=img.filter(ImageFilter.UnsharpMask(radius=1.2,percent=int(sharp),threshold=2))
 return img
def _hue_rgb(hue):
 import colorsys
 r,g,b=colorsys.hsv_to_rgb((hue%360)/360.0,1,1)
 return (r*2-1,g*2-1,b*2-1)  # -1..1 방향 벡터
def apply_extras(img,settings):
 """v32: 톤커브/파라메트릭/HSL/컬러그레이딩/비네팅/그레인 (PIL만 사용, numpy 없음)."""
 from PIL import Image,ImageDraw,ImageFilter
 ex=clean_extras(settings)
 if not ex: return img
 # 톤커브 + 파라메트릭 -> LUT
 lut=list(range(256))
 if ex.get("tone_curve"):
  pts=[(0.0,ex["tone_curve"][0][1])]+[(float(a),float(b)) for a,b in ex["tone_curve"]]+[(255.0,ex["tone_curve"][-1][1])]
  for i in range(256):
   for (x0,y0),(x1,y1) in zip(pts,pts[1:]):
    if x0<=i<=x1:
     lut[i]=int(round(y0 if x1==x0 else y0+(y1-y0)*(i-x0)/(x1-x0))); break
 if ex.get("parametric"):
  par=ex["parametric"]; base=lut[:]
  for i in range(256):
   x=i/255.0; d=0.0
   d+=par.get("shadows",0)/100*0.18*max(0,1-x/0.25)**2 if x<0.25 else 0
   d+=par.get("darks",0)/100*0.15*max(0,1-abs(x-0.35)/0.25)**2
   d+=par.get("lights",0)/100*0.15*max(0,1-abs(x-0.65)/0.25)**2
   d+=par.get("highlights",0)/100*0.18*max(0,(x-0.75)/0.25)**2 if x>0.75 else 0
   lut[i]=max(0,min(255,int(round(base[i]+d*255))))
 if lut!=list(range(256)): img=img.point(lut*3)
 # v33: RGB 채널별 커브
 if ex.get("rgb_curves"):
  def _clut(cp):
   pts=[(0.0,cp[0][1])]+[(float(a),float(b)) for a,b in cp]+[(255.0,cp[-1][1])]
   out=list(range(256))
   for i in range(256):
    for (x0,y0),(x1,y1) in zip(pts,pts[1:]):
     if x0<=i<=x1:
      out[i]=max(0,min(255,int(round(y0 if x1==x0 else y0+(y1-y0)*(i-x0)/(x1-x0))))); break
   return out
  chans=list(img.split())
  for ci,ch in enumerate(("r","g","b")):
   if ex["rgb_curves"].get(ch): chans[ci]=chans[ci].point(_clut(ex["rgb_curves"][ch]))
  img=Image.merge("RGB",tuple(chans))
 # v33: 캘리브레이션 근사 — R/G/B 원색 색상대 hue·채도 이동 + 그림자 틴트
 if ex.get("calibration"):
  cal=ex["calibration"]
  hsv=img.convert("HSV"); H,S,V=hsv.split()
  for cen,hk,sk in ((0,"red_hue","red_sat"),(85,"green_hue","green_sat"),(170,"blue_hue","blue_sat")):
   if not (cal.get(hk) or cal.get(sk)): continue
   mask=H.point([max(0,int(255*(1-min(abs(i-cen),256-abs(i-cen))/42))) for i in range(256)])
   mask=Image.composite(mask,Image.new("L",img.size,0),S.point(lambda i:min(255,i*3)))
   if cal.get(hk):
    shift=int(round(cal[hk]/100*28))
    H=Image.composite(H.point([(i+shift)%256 for i in range(256)]),H,mask)
   if cal.get(sk):
    f=1+cal[sk]/100*0.7
    S=Image.composite(S.point([max(0,min(255,int(i*f))) for i in range(256)]),S,mask)
  img=Image.merge("HSV",(H,S,V)).convert("RGB")
  if cal.get("shadow_tint"):
   amt=cal["shadow_tint"]/100*0.10  # + 마젠타 / - 그린, 그림자만
   chans=list(img.split())
   for ci,sgn in enumerate((1,-1,1)):
    lut=[max(0,min(255,int(round(i+sgn*amt*255*max(0,1-i/160)**2)))) for i in range(256)]
    chans[ci]=chans[ci].point(lut)
   img=Image.merge("RGB",tuple(chans))
 # HSL 색상별 조정 (HSV 채널 + 색상대 마스크)
 if ex.get("hsl"):
  centers={"red":0,"orange":21,"yellow":42,"green":85,"aqua":128,"blue":170,"purple":191,"magenta":213}
  hsv=img.convert("HSV"); H,S,V=hsv.split()
  for c,d in ex["hsl"].items():
   cen=centers[c]
   mask=H.point([max(0,int(255*(1-min(abs(i-cen),256-abs(i-cen))/28))) for i in range(256)])
   # 채도 낮은 픽셀은 색상대 조정에서 제외
   mask=Image.composite(mask,Image.new("L",img.size,0),S.point(lambda i:min(255,i*3)))
   if d.get("h"):
    shift=int(round(d["h"]/100*21))
    H=Image.composite(H.point([(i+shift)%256 for i in range(256)]),H,mask)
   if d.get("s"):
    f=1+d["s"]/100
    S=Image.composite(S.point([max(0,min(255,int(i*f))) for i in range(256)]),S,mask)
   if d.get("l"):
    f=1+d["l"]/100*0.6
    V=Image.composite(V.point([max(0,min(255,int(i*f))) for i in range(256)]),V,mask)
  img=Image.merge("HSV",(H,S,V)).convert("RGB")
 # 컬러그레이딩: 채널별 LUT로 그림자/중간/하이라이트에 색 입히기
 if ex.get("color_grade"):
  cg=ex["color_grade"]; bal=cg.get("balance",0)/100*0.3
  chans=[]
  for ci in range(3):
   lut=[]
   for i in range(256):
    x=i/255.0; delta=0.0
    for zone,w in (("shadow",max(0,1-x*1.6+bal)**2),("midtone",max(0,1-abs(x-0.5)*2)**2),
                   ("highlight",max(0,x*1.6-0.6+bal)**2),("global",0.5)):
     d=cg.get(zone)
     if d: delta+=_hue_rgb(d["hue"])[ci]*(d["sat"]/100)*0.22*w
    lut.append(max(0,min(255,int(round(i+delta*255)))))
   chans.append(lut)
  r,g,b=img.split()
  img=Image.merge("RGB",(r.point(chans[0]),g.point(chans[1]),b.point(chans[2])))
 # 비네팅
 if (ex.get("vignette") or {}).get("amount"):
  vg=ex["vignette"]; W,H=img.size
  sc=min(1,600/max(W,H)); w,h=max(2,int(W*sc)),max(2,int(H*sc))
  mid=vg.get("midpoint",50)/100; feather=max(0.05,vg.get("feather",50)/100)
  mask=Image.new("L",(w,h),0); dr=ImageDraw.Draw(mask)
  rx,ry=w*(0.35+mid*0.65),h*(0.35+mid*0.65)
  dr.ellipse([w/2-rx,h/2-ry,w/2+rx,h/2+ry],fill=255)
  mask=mask.filter(ImageFilter.GaussianBlur(max(1,min(w,h)*feather*0.35)))
  if (w,h)!=(W,H): mask=mask.resize((W,H),Image.BILINEAR)
  amt=vg["amount"]/100
  dark=img.point([max(0,min(255,int(i*(1-abs(amt)*0.85)))) for i in range(256)]*3) if amt<0 else \
       img.point([max(0,min(255,int(i+(255-i)*amt*0.7))) for i in range(256)]*3)
  img=Image.composite(img,dark,mask)
 # 그레인
 if (ex.get("grain") or {}).get("amount"):
  gr=ex["grain"]; W,H=img.size
  size=max(0.2,gr.get("size",25)/25)
  nw,nh=max(2,int(W/size)),max(2,int(H/size))
  noise=Image.effect_noise((nw,nh),28).convert("RGB")
  if (nw,nh)!=(W,H): noise=noise.resize((W,H),Image.BILINEAR)
  img=Image.blend(img,noise,min(0.5,gr["amount"]/100*0.45))
 return img
def load_full_source(path):
 """내보내기용 원본 로딩. 미리보기 캐시(q85 축소본)를 거치지 않는다.
 RAW: 내장 프리뷰 원본 크기 그대로. 단, 요청이 원본 크기(0)이거나
 내장 프리뷰가 요청보다 작으면 LibRaw 전체 현상(-h 절반 크기 제거)으로 간다."""
 from PIL import Image,ImageOps
 if path.suffix.lower() in RAW_EXTS:
  src,how=raw_bytes(path)
  if src:
   img=Image.open(io.BytesIO(src)); img.load()
   try: po=img.getexif().get(274)
   except Exception: po=None
   if po and 2<=int(po)<=8: img=ImageOps.exif_transpose(img)
   elif how=="embedded": img=apply_orientation(img,source_orientation(path))
   return img.convert("RGB"),"raw-"+how,img.info.get("icc_profile")
  raise ValueError("RAW 원본 로딩 실패 (미지원 RAW일 수 있음)")
 img=Image.open(path); img.load()
 icc=img.info.get("icc_profile")
 img=ImageOps.exif_transpose(img)
 return img.convert("RGB"),"original",icc

def render_export(path,settings,width,quality=100,full=False,allow_small=False):
 """전역 보정 → 마스크별 부분 보정. 미리보기와 내보내기가 같은 보정 코드.
 width=긴 변 px, 0=원본 크기. full=True(내보내기)면 원본에서 직접 렌더하고
 미리보기 캐시를 쓰지 않는다. 원본보다 크게 확대하지 않는다."""
 from PIL import Image,ImageFilter
 if full:
  img,how,icc=load_full_source(path)
  # v53: 품질은 v48로 복귀. v48 내보내기는 카메라 내장 JPEG(본체에서
  # 노이즈 제거+샤프닝까지 끝난 그림, ~3MB)를 그대로 썼고 사용자가 가장
  # 좋다고 확인했다. v49~v52는 LibRaw 현상본으로 바꿨는데 톤매칭·NR·
  # 샤프닝을 얹어도 내장본보다 품질이 나빴다. 그래서 내장본이 요청 크기를
  # 채우면 현상하지 않고 내장본을 그대로 쓴다(빠르고 미리보기와 같은 그림).
  # LibRaw 현상은 내장본이 요청보다 작을 때만 쓴다.
  if path.suffix.lower() in RAW_EXTS and (width==0 or width>=3000):
   if how=="raw-embedded" and max(img.size)>=(width or 2049):
    pass  # v48 방식 그대로: 내장본 사용
   else:
    dimg,err=libraw_full(path)
    if dimg is not None and max(dimg.size)>=max(img.size):
     img,how,icc=dimg,"raw-libraw-full",None
    elif dimg is not None and width and max(dimg.size)>=width:
     img,how,icc=dimg,"raw-libraw-full",None
    elif not allow_small and width and max(img.size)<width:
     raise ValueError(f"원본 현상 실패로 {img.size[0]}×{img.size[1]} 내장 프리뷰만 있어. 요청 {width}px보다 작아 중단함. 원인: {err or '알 수 없음'}")
    elif not allow_small and width==0 and max(img.size)<=2048:
     raise ValueError(f"원본 현상 실패로 {img.size[0]}×{img.size[1]} 내장 프리뷰만 있어. 원본 크기라고 속이고 내보내지 않음. 원인: {err or '알 수 없음'}")
    elif how=="raw-embedded":
     how="raw-embedded-fallback"
 else:
  data,_=make_preview(path,width or 1200,cap=6000)
  img=Image.open(io.BytesIO(data)).convert("RGB"); how,icc="preview",None
 src_size=img.size
 img=apply_geometry(img,settings)
 if width and max(img.size)>width:
  img.thumbnail((width,width),Image.LANCZOS)
  img=img.filter(ImageFilter.UnsharpMask(radius=1.2,percent=60,threshold=2))
 img=apply_sliders(img,settings,sharp_default=40)
 img=apply_extras(img,settings)
 for m in clean_masks(settings.get("masks")):
  if not any(m.get(k) for k in MASK_KEYS): continue
  local=apply_sliders(img.copy(),m,sharp_default=0)
  img=Image.composite(local,img,mask_alpha(m,img.size))
 q=max(50,min(100,int(quality)))
 buf=io.BytesIO()
 kw={"quality":q,"optimize":True,"subsampling":0}  # 항상 4:4:4 색 번짐 방지
 if icc: kw["icc_profile"]=icc
 img.save(buf,"JPEG",**kw)
 return buf.getvalue(),img.size,src_size,how
UI=open(Path(__file__).with_name("ui.html"),encoding="utf-8").read() if Path(__file__).with_name("ui.html").exists() else "<h1>LightCraft NAS v17</h1>"
_HEAVY=threading.BoundedSemaphore(6)  # v41: 미리보기·렌더 동시 실행 상한 (NAS 과부하 방지)
class H(BaseHTTPRequestHandler):
 protocol_version="HTTP/1.1"  # keep-alive: 요청마다 새 연결(Tailscale 핸드셰이크) 안 함
 timeout=300
 def log_message(self,*a): pass
 def send_busy(self):
  b=json.dumps({"error":"서버 바쁨, 잠시 후 다시 시도"},ensure_ascii=False).encode()
  self.send_response(503); self.send_header("Content-Type","application/json; charset=utf-8")
  self.send_header("Retry-After","2"); self.send_header("Content-Length",str(len(b)))
  self.end_headers(); self.wfile.write(b)
 def send_json(self,code,obj):
  b=json.dumps(obj,ensure_ascii=False).encode(); self.send_response(code)
  self.send_header("Content-Type","application/json; charset=utf-8")
  self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
 def body_json(self):
  n=int(self.headers.get("Content-Length") or 0)
  if n>2_000_000: raise ValueError("too large")
  return json.loads(self.rfile.read(n) or b"{}")
 def device(self,qs=None):
  a=self.headers.get("Authorization","")
  token=a[7:] if a.startswith("Bearer ") else (qs or {}).get("t",[""])[0]
  if not token: return None
  h=sha(token)
  for d in load()["devices"].values():
   if d.get("token_hash") and hmac.compare_digest(d["token_hash"],h) and d["status"]=="approved": return d
  return None
 def admin_ok(self): return bool(ADMIN_TOKEN) and hmac.compare_digest(self.headers.get("X-Admin-Token",""),ADMIN_TOKEN)
 def do_GET(self):
  try: self._get()
  except (BrokenPipeError,ConnectionResetError): self.close_connection=True
  except Exception as e:
   try: self.send_json(500,{"error":"서버 오류: "+str(e)})
   except Exception: self.close_connection=True
 def _get(self):
  u=urlparse(self.path); p,qs=u.path,parse_qs(u.query)
  if p=="/health": return self.send_json(200,{"ok":True,"service":"lightcraft-gateway","version":53,"raw_preview":True,"photos_dir_exists":PHOTOS.exists(),"data_writable":DATA_WRITABLE,**index_info(),"index_count":len(_PC["files"])})
  if p in ("/","/app"):
   b=open(Path(__file__).with_name("ui.html"),encoding="utf-8").read().encode(); self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
   self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b); return
  if p=="/api/me":
   d=self.device(qs); return self.send_json(200 if d else 401,{"device":d["name"]} if d else {"error":"승인된 기기가 아님"})
  if p=="/api/photos":
   if not self.device(qs): return self.send_json(401,{"error":"승인된 기기가 아님"})
   files=photo_files(force_refresh=qs.get("refresh",["0"])[0]=="1"); total_all=len(files)
   sg=qs.get("scope_group",[""])[0]; sk=qs.get("scope_key",[""])[0]
   # 범위(scope)는 분류(group)보다 먼저 적용: 폴더 선택 후 시간별을 눌러도 그 폴더 안에서만 분류됨.
   # scope2는 폴더 안에서 특정 기간까지 좁힐 때 쓰는 두 번째 범위.
   for _sg,_sk in ((sg,sk),(qs.get("scope2_group",[""])[0],qs.get("scope2_key",[""])[0])):
    if _sg in ("hour","day","month","year","folder") and _sk:
     files=[f for f in files if file_group_key(f,_sg)==_sk]
   tokens=[t.lower() for t in qs.get("q",[""])[0].split() if t]
   if tokens: files=[f for f in files if search_match(f,tokens)]
   group=qs.get("group",["all"])[0]
   if group not in ("all","hour","day","month","year","folder"): group="all"
   sort=qs.get("sort",["recent"])[0]
   if sort not in SORTS: sort="recent"
   if group=="folder" and qs.get("list_only",["0"])[0]=="1":
    # 폴더 목록 먼저: 사진 썸네일 없이 폴더만. 선택하면 그때 사진 로딩.
    fsort=qs.get("folder_sort",["mtime_desc"])[0]
    if fsort not in FOLDER_SORTS: fsort="mtime_desc"
    stats=sort_folders(folder_stats(files,(_PC["t"],sg,sk,tuple(tokens))),fsort)
    try: goff=max(0,int(qs.get("groups_offset",["0"])[0])); glim=max(1,min(100,int(qs.get("groups_limit",["60"])[0])))
    except Exception: goff,glim=0,60
    def _fmt_ts(ts): return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else ""
    glist=[{"key":a["key"],"label":a["label"],"count":a["count"],
      "latest":_fmt_ts(a["latest_ts"]),"modified":_fmt_ts(a["modified_ts"])}
     for a in stats[goff:goff+glim]]
    return self.send_json(200,{"count":len(files),"total_all":total_all,"scan_ms":_PC["scan_ms"],**index_info(),"group":group,"sort":sort,"folder_sort":fsort,"groups":glist,"groups_total":len(stats),"groups_offset":goff,"group_count":len(stats),"photos":[]})
   groups=[]; groups_total=0; groups_offset=0
   if group!="all":
    sel=qs.get("key",[""])[0]
    if qs.get("grouped",["0"])[0]=="1" and not sel:
     try: soff=max(0,int(qs.get("section_offset",["0"])[0])); slim=max(1,min(8,int(qs.get("section_limit",["4"])[0]))); prev=max(1,min(24,int(qs.get("preview",["9"])[0])))
     except Exception: soff,slim,prev=0,4,9
     buckets={}
     for f in sort_files(files,sort):
      buckets.setdefault(file_group_key(f,group),[]).append(f)
     keys=list(buckets) if group=="folder" else sorted(buckets,reverse=(sort!="old"))
     secs=[{"key":k,"label":file_group_label(k,group),"count":len(buckets[k]),
       "photos":[{"name":rel_fast(f),"raw":f.suffix.lower() in RAW_EXTS,"date":photo_dt(f).strftime("%Y-%m-%d %H:%M")} for f in buckets[k][:prev]]}
       for k in keys[soff:soff+slim]]
     try: goff=max(0,int(qs.get("groups_offset",["0"])[0])); glim=max(1,min(100,int(qs.get("groups_limit",["60"])[0])))
     except Exception: goff,glim=0,60
     glist=[{"key":k,"label":file_group_label(k,group),"count":len(buckets[k])} for k in keys[goff:goff+glim]]
     prewarm_thumbs([f for k in keys[soff:soff+slim] for f in buckets[k][:prev]])
     return self.send_json(200,{"count":len(files),"total_all":total_all,"scan_ms":_PC["scan_ms"],**index_info(),"group":group,"sort":sort,"groups":glist,"groups_total":len(keys),"groups_offset":goff,"group_count":len(keys),"section_offset":soff,"sections":secs,"photos":[]})
    counts={}
    for f in sort_files(files,sort):
     k=file_group_key(f,group); counts[k]=counts.get(k,0)+1
    gkeys=list(counts) if group=="folder" else sorted(counts,reverse=(sort!="old"))
    try: goff=max(0,int(qs.get("groups_offset",["0"])[0])); glim=max(1,min(100,int(qs.get("groups_limit",["60"])[0])))
    except Exception: goff,glim=0,60
    groups=[{"key":k,"label":file_group_label(k,group),"count":counts[k]} for k in gkeys[goff:goff+glim]]
    groups_total=len(gkeys); groups_offset=goff
    if sel: files=[f for f in files if file_group_key(f,group)==sel]
   files=sort_files(files,sort)  # 그룹 필터 뒤, 페이지 자르기 전: 전체 순서 기준
   try: off=max(0,int(qs.get("offset",["0"])[0])); lim=max(1,min(60,int(qs.get("limit",["30"])[0])))
   except Exception: off,lim=0,30
   page=files[off:off+lim]; prewarm_thumbs(page)
   return self.send_json(200,{"count":len(files),"total_all":total_all,"scan_ms":_PC["scan_ms"],**index_info(),"offset":off,"group":group,"sort":sort,"groups":groups,"groups_total":groups_total,"groups_offset":groups_offset,"photos":[{"name":rel_fast(f),"raw":f.suffix.lower() in RAW_EXTS,"date":photo_dt(f).strftime("%Y-%m-%d %H:%M")} for f in page]})
  if p=="/api/preview":
   if not self.device(qs): return self.send_json(401,{"error":"승인된 기기가 아님"})
   f=safe_photo(qs.get("name",[""])[0])
   if not f: return self.send_json(404,{"error":"사진 없음"})
   try: w=int(qs.get("w",["1600"])[0])
   except Exception: w=1600
   # 캐시 먼저: 있으면 생성 대기열(_HEAVY)을 거치지 않고 바로 준다
   data,hit=cached_preview(f,w); how="cache"
   if data is None:
    if not _HEAVY.acquire(timeout=25):
     return self.send_busy()
    try: data,how=make_preview(f,w)
    except Exception as e: return self.send_json(422,{"error":str(e)})
    finally: _HEAVY.release()
   etag='"'+hashlib.sha256(data).hexdigest()[:20]+'"'
   if self.headers.get("If-None-Match")==etag:
    self.send_response(304); self.send_header("ETag",etag)
    self.send_header("Cache-Control","private,max-age=604800,immutable"); self.end_headers(); return
   self.send_response(200); self.send_header("Content-Type","image/jpeg"); self.send_header("X-Preview-Source",how)
   self.send_header("ETag",etag)
   self.send_header("Cache-Control","private,max-age=604800,immutable"); self.send_header("Content-Length",str(len(data)))
   self.end_headers(); self.wfile.write(data); return
  if p=="/api/xmp":
   if not self.device(qs): return self.send_json(401,{"error":"승인된 기기가 아님"})
   f=safe_photo(qs.get("name",[""])[0])
   if not f: return self.send_json(404,{"error":"사진 없음"})
   side=f.with_suffix(".xmp")
   if side.exists(): return self.send_json(200,{"source":"sidecar","settings":recover_settings(parse_xmp(side.read_text(errors="ignore")))})
   q=DATA/"xmp-queue"; c=sorted(q.glob(f"*-{stem_key(rel_name(f))}-{f.stem}.xmp")) if q.exists() else []
   if c: return self.send_json(200,{"source":"queue","settings":recover_settings(parse_xmp(c[-1].read_text(errors="ignore")))})
   return self.send_json(200,{"source":"none","settings":{}})
  if p=="/api/presets":
   if not self.device(qs): return self.send_json(401,{"error":"승인된 기기가 아님"})
   saved=load().get("presets",[])
   return self.send_json(200,{"presets":BUILTIN_PRESETS+saved})
  if p=="/api/admin/devices":
   if not self.admin_ok(): return self.send_json(401,{"error":"admin token 필요"})
   return self.send_json(200,{"devices":[{k:v for k,v in d.items() if k!="token_hash"} for d in load()["devices"].values()]})
  return self.send_json(404,{"error":"not found"})
 def do_POST(self):
  try: self._post()
  except (BrokenPipeError,ConnectionResetError): self.close_connection=True
  except Exception as e:
   try: self.send_json(500,{"error":"서버 오류: "+str(e)})
   except Exception: self.close_connection=True
 def _post(self):
  p=urlparse(self.path).path
  try: data=self.body_json()
  except Exception: return self.send_json(400,{"error":"JSON 형식 오류"})
  if p=="/api/devices/register":
   name=str(data.get("name","")).strip()[:60]
   if not name: return self.send_json(400,{"error":"기기 이름 필요"})
   with LOCK:
    st=load(); did=secrets.token_hex(8)
    st["devices"][did]={"id":did,"name":name,"status":"pending","created":int(time.time())}; save(st)
   return self.send_json(201,{"device_id":did,"status":"pending","next":"관리자 승인 대기"})
  if p=="/api/admin/register-and-approve":
   if not self.admin_ok(): return self.send_json(401,{"error":"ADMIN_TOKEN 틀림. .env에 새로 정한 비밀번호랑 똑같이 넣어"})
   name=str(data.get("name","Galaxy S25 Ultra")).strip()[:60] or "Galaxy S25 Ultra"
   with LOCK:
    st=load(); did=secrets.token_hex(8); token=secrets.token_urlsafe(32)
    st["devices"][did]={"id":did,"name":name,"status":"approved","created":int(time.time()),"token_hash":sha(token)}; save(st)
   return self.send_json(201,{"device_id":did,"status":"approved","device_token":token,"data_writable":DATA_WRITABLE})
  m=re.fullmatch(r"/api/admin/devices/([0-9a-f]+)/(approve|revoke)",p)
  if m:
   if not self.admin_ok(): return self.send_json(401,{"error":"admin token 필요"})
   with LOCK:
    st=load(); d=st["devices"].get(m.group(1))
    if not d: return self.send_json(404,{"error":"기기 없음"})
    if m.group(2)=="approve":
     token=secrets.token_urlsafe(32); d.update(status="approved",token_hash=sha(token)); save(st)
     return self.send_json(200,{"device_id":d["id"],"status":"approved","device_token":token,"note":"한 번만 표시. 폰에 저장"})
    d.update(status="revoked"); d.pop("token_hash",None); save(st)
    return self.send_json(200,{"device_id":d["id"],"status":"revoked"})
  if p in ("/api/export","/api/render"):
   if not self.device(): return self.send_json(401,{"error":"승인된 기기가 아님"})
   f=safe_photo(str(data.get("filename","")))
   if not f: return self.send_json(404,{"error":"사진 없음"})
   s=data.get("settings") or {}
   if not isinstance(s,dict): return self.send_json(400,{"error":"settings 객체 필요"})
   # width: 긴 변 px, 0=원본 크기. quality: JPEG 품질 (기본 100)
   try: width=int(data.get("width",0))
   except Exception: width=0
   if width!=0: width=max(320,min(12000,width))
   try: quality=max(50,min(100,int(data.get("quality",100))))
   except Exception: quality=100
   if not _HEAVY.acquire(timeout=25 if p=="/api/render" else 120):
    return self.send_busy()
   try: jpg,out_size,src_size,src_how=render_export(f,s,width,quality,full=(p=="/api/export"),allow_small=bool(data.get("allow_small")))
   except Exception as e: return self.send_json(422,{"error":"JPEG 내보내기 실패: "+str(e)})
   finally: _HEAVY.release()
   base=re.sub(r"[^A-Za-z0-9._-]","_",f.stem)+"-edited"
   if p=="/api/export":
    # 폰 다운로드 폴더 덮어쓰기 방지: 같은 이름 내보낼 때마다 (1),(2)... 번호 증가.
    # 미리보기(/api/render)는 번호를 쓰지 않음. 번호는 NAS state에 저장돼 폰 바꿔도 이어짐.
    with LOCK:
     st=load(); counts=st.setdefault("exports",{}); n=int(counts.get(base,0))+1
     counts[base]=n; save(st)
    fname=f"{base} ({n}).jpg"
   else:
    fname=base+".jpg"
   self.send_response(200); self.send_header("Content-Type","image/jpeg")
   self.send_header("Content-Disposition",f'attachment; filename="{fname}"')
   self.send_header("X-Export-Filename",fname)
   self.send_header("X-Export-Width",str(out_size[0])); self.send_header("X-Export-Height",str(out_size[1]))
   self.send_header("X-Export-Source",src_how); self.send_header("X-Export-Quality",str(quality))
   self.send_header("Content-Length",str(len(jpg))); self.end_headers(); self.wfile.write(jpg); return
  if p in ("/api/presets","/api/presets/import","/api/presets/delete"):
   if not self.device(): return self.send_json(401,{"error":"승인된 기기가 아님"})
   if p=="/api/presets/delete":
    pid=str(data.get("id",""))
    with LOCK:
     st=load(); before=len(st.get("presets",[]))
     st["presets"]=[x for x in st.get("presets",[]) if x.get("id")!=pid]; save(st)
    if len(st["presets"])==before: return self.send_json(404,{"error":"프리셋 없음 (기본 프리셋은 삭제 불가)"})
    return self.send_json(200,{"deleted":pid})
   name=str(data.get("name","")).strip()[:40]
   if not name: return self.send_json(400,{"error":"프리셋 이름 필요"})
   if p=="/api/presets/import":
    content=str(data.get("content",""))
    if not content or len(content)>1_000_000: return self.send_json(400,{"error":"XMP 내용 필요"})
    parsed=parse_xmp(content)
    settings=clean_preset_settings(parsed)
    if not settings: return self.send_json(422,{"error":"인식되는 보정값이 없어. 라이트룸 XMP/.lrtemplate 프리셋 파일인지 확인해"})
    xname=parse_preset_name(content)
    if xname and (not name or name.lower() in ("preset","프리셋")): name=xname
    source="import"
   else:
    settings=clean_preset_settings(data.get("settings") or {})
    if not settings: return self.send_json(400,{"error":"보정값 필요"})
    source="user"
   preset={"id":"p"+secrets.token_hex(6),"name":name,"builtin":False,"source":source,
           "settings":settings,"created":int(time.time())}
   with LOCK:
    st=load(); st.setdefault("presets",[]).append(preset); save(st)
   return self.send_json(201,{"preset":preset,"applied":sorted(settings.keys()),"applied_count":len(settings)})
  if p in ("/api/develop","/api/xmp"):
   if not self.device(): return self.send_json(401,{"error":"승인된 기기가 아님"})
   if p=="/api/develop":
    f=safe_photo(str(data.get("filename","")))
    if not f: return self.send_json(404,{"error":"사진 없음"})
    s=data.get("settings") or {}
    if not isinstance(s,dict): return self.send_json(400,{"error":"settings 객체 필요"})
    s=recover_settings(dict(s)); s.pop("_recovered",None)
    content=build_xmp(s); name=f"{stem_key(rel_name(f))}-{f.stem}.xmp"
   else:
    name=Path(str(data.get("filename",""))).name; content=str(data.get("content",""))
    if not name.lower().endswith(".xmp") or not content: return self.send_json(400,{"error":".xmp 파일명과 내용 필요"})
   q=DATA/"xmp-queue"; q.mkdir(parents=True,exist_ok=True)
   out=q/f"{int(time.time()*1000)}-{name}"; out.write_text(content,encoding="utf-8")
   return self.send_json(201,{"queued":out.name,"xmp":content if p=="/api/develop" else None,"note":"원본 옆으로 옮기거나 LightCraft XMP 읽기 하면 반영"})
  return self.send_json(404,{"error":"not found"})
if __name__=="__main__":
 if not ADMIN_TOKEN: raise SystemExit("ADMIN_TOKEN 환경변수 필요 (.env 참고)")
 DATA.mkdir(parents=True,exist_ok=True); print(f"lightcraft-gateway v53 :{PORT}",flush=True)
 if _load_disk_index():
  print(f"index cache loaded: {len(_PC['files'])} files, age {int(time.time()-_PC['t'])}s",flush=True)
  if time.time()-_PC["t"]>_INDEX_TTL: _refresh_async()
 else:
  print("no index cache yet, scanning in background",flush=True); _refresh_async()
 class Srv(ThreadingHTTPServer):
  daemon_threads=True; request_queue_size=128; allow_reuse_address=True
  def handle_error(self,request,client_address): pass  # 끊긴 연결 스택트레이스 억제
 Srv(("0.0.0.0",PORT),H).serve_forever()
