# Run: python scripts/bake-hound.py src/assets/hound.bin 0.0115 30000   (needs numpy, scikit-image, fast-simplification)
"""bloodhound's head, sculpted from distance fields and baked to a small mesh: position, normal, tone (light, shadow, coat) and how much
a point belongs to a hanging ear. Little-endian: u32 vertices, u32 indices, then 10 bytes a vertex, then u16 indices."""
import sys, numpy as np
from skimage.measure import marching_cubes
import fast_simplification
f=np.float32; V=lambda *a: np.array(a,f)
ln=lambda v: np.sqrt((v*v).sum(-1)); clamp=np.clip
def ss(a,b,x): t=clamp((x-a)/(b-a),0,1); return t*t*(3-2*t)
def ell(p,r): r=V(*r) if not isinstance(r,np.ndarray) else r; k0=ln(p/r); k1=ln(p/(r*r))+1e-9; return k0*(k0-1)/k1
def smin(a,b,k): h=np.maximum(k-np.abs(a-b),0)/k; return np.minimum(a,b)-h*h*k*.25
def smax(a,b,k): return -smin(-a,-b,k)
def cap(p,a,b,ra,rb): a,b=V(*a),V(*b); pa,ba=p-a,b-a; h=clamp((pa@ba)/(ba@ba),0,1); return ln(pa-h[:,None]*ba)-(ra+(rb-ra)*h)
def rot(p,i,j,a): c,s=np.cos(a),np.sin(a); q=p.copy(); q[:,i]=c*p[:,i]+s*p[:,j]; q[:,j]=-s*p[:,i]+c*p[:,j]; return q
def ear(p):
    q=p.copy(); q[:,0]=np.abs(p[:,0]); e=q-V(.37,.36,-.1); e=rot(e,0,1,-.17); e=rot(e,1,2,-.13)
    e[:,0]+=.045*np.sin(e[:,1]*6.5+e[:,2]*5)
    g=e-V(.05,-.5,.02); r=np.stack([np.full(len(p),.058),np.full(len(p),.6),.23-.07*ss(-.35,.05,e[:,1])],-1).astype(f)
    return smin(ell(g,r),ell(e-V(.01,-.02,0),(.1,.12,.16)),.12)
def rest(p):
    x,y,z=p.T; q=p.copy(); q[:,0]=np.abs(x); X=q[:,0]
    d=ell(p-V(0,.4,-.16),(.375,.33,.5)); d=smin(d,ell(p-V(0,.6,-.46),(.13,.13,.2)),.26); d=smin(d,ell(q-V(.2,.12,.08),(.19,.25,.28)),.18)
    m=cap(p,(0,.15,.2),(0,-.13,.94),.215,.175); m=smin(m,ell(q-V(.115,-.31,.72),(.13,.27,.27)),.12); m=smin(m,ell(q-V(.13,-.3,.46),(.11,.2,.22)),.12)
    m=smax(m,-(np.hypot(x*1.4,(y+.3)*.5)-.014)-(z<=.7)*.2,.05); d=smin(d,m,.14); d=smin(d,cap(p,(0,-.1,.05),(0,-.43,.72),.17,.095),.09)
    b=q-V(.165,.43,.3); b[:,1]+=b[:,0]*.62; d=smin(d,ell(b,(.14,.058,.11)),.07)
    g=q-V(.215,.255,.43); g[:,1]+=g[:,0]*.35; d=smax(d,-(ln(g*V(1,1.25,1))-.088),.06)
    d=smin(d,ln(q-V(.2,.25,.335))-.064,.01)
    u=q-V(.215,.312,.352); u[:,1]+=u[:,0]*.75; d=smin(d,ell(u,(.1,.036,.07)),.03)
    k=q-V(.21,.172,.366); k[:,1]-=k[:,0]**2*3; d=smin(d,ell(k,(.095,.03,.066)),.045)
    d=d+.008*ss(.38,.5,y)*ss(.76,.6,y)*ss(.26,0,X)*ss(-.2,.1,z)*np.sin(y*58-X*13)
    d=d+.007*ss(.17,.27,X)*ss(-.32,-.05,y)*ss(.12,.02,y)*ss(-.1,.15,z)*np.sin((y+z*.9)*44)
    n=p-V(0,-.06,1.09); na=n.copy(); na[:,0]=np.abs(n[:,0]); o=ell(n,(.128,.1,.1)); o=smin(o,ell(na-V(.07,-.01,.03),(.058,.058,.058)),.04)
    o=smax(o,-(ln((na-V(.066,-.012,.1))*V(1,1.3,1))-.032),.02); d=smin(d,o,.03)
    t=cap(p,(0,-.12,-.2),(0,-1.1,-.16),.24,.31)+.012*np.sin((y-z*.5)*24)*ss(0,.2,z)*ss(-.3,-.5,y); t=smin(t,cap(p,(0,.2,-.44),(0,-1.5,-.9),.27,.5),.3-.04)
    return smin(d,t,.2)
head=lambda p: smin(rest(p),ear(p),.035)
mix=lambda a,b,t: a+(b-a)*t
def coat(p):
    q=p.copy(); q[:,0]=np.abs(p[:,0]); X,y,z=q.T
    c=mix(.5,.88,ss(.42,.12,y)*ss(-.3,.15,z)); c=mix(c,.24,ss(.37,.43,X)*ss(-.75,-.6,y)*ss(.5,.4,y)*ss(-.42,-.3,z))
    c=mix(c,.95,ss(.1,.03,ln((q-V(.15,.45,.4))*V(1,1.5,.5)))*.85); c=mix(c,.035,ss(.165,.13,ln((p-V(0,-.06,1.1))*V(1,1.2,1))))
    c=mix(c,.02,ss(.082,.069,ln(q-V(.2,.25,.335)))); return mix(c,.7,ss(-.2,-.6,y)*ss(.42,.36,X)*ss(.5,.2,z))
def many(fn,p,n=400000): return np.concatenate([fn(p[i:i+n]) for i in range(0,len(p),n)])
step,target=float(sys.argv[2]),int(sys.argv[3]); lo,hi=V(-.72,-1.42,-1.35),V(.72,.84,1.26); ax=[np.arange(l,h,step,f) for l,h in zip(lo,hi)]
grid=np.stack(np.meshgrid(*ax,indexing="ij"),-1).reshape(-1,3); vol=many(head,grid).reshape([len(a) for a in ax]); print("grid",vol.shape)
v,t,_,_=marching_cubes(vol,0,spacing=(step,)*3); v=(v+lo).astype(f); print("raw",len(v),len(t))
v,t=fast_simplification.simplify(v,t.astype(np.int32),target_count=target); v=v.astype(f)
def normal(p):
    e=.004; g=np.stack([many(head,p+V(*(e*(i==k) for i in range(3))))-many(head,p-V(*(e*(i==k) for i in range(3)))) for k in range(3)],-1); return g/(ln(g)[:,None]+1e-9)
for _ in range(3): v=v-normal(v)*many(head,v)[:,None]  # back onto the surface
n=normal(v)
ao=sum(np.maximum(0,.055*i-many(head,v+n*.055*i))/(.055*i) for i in range(1,5)); ao=clamp(1-ao*.3,0,1)
# light as for a head turned three quarters to the left; it stays with the head, which only sways
a=-.72; L=V(-.55,.7,.62); L=L/np.linalg.norm(L); c,s=np.cos(.72),np.sin(.72); l=np.array([c*L[0]+s*L[2],L[1],-s*L[0]+c*L[2]],f)
R=V(.9,.1,.2); R/=np.linalg.norm(R); r=np.array([c*R[0]+s*R[2],R[1],-s*R[0]+c*R[2]],f)
sh=np.ones(len(v),f); st=np.full(len(v),.04,f)
for _ in range(22): d=many(head,v+l*st[:,None]); sh=np.minimum(sh,8*d/st); st=st+clamp(d,.03,.14)
sh=clamp(sh,0,1); lit=np.maximum(n@l,0)*mix(.35,1,sh)*.95+(.24+.14*n[:,1])*ao+.16*np.maximum(n@r,0)
tone=clamp(np.power(np.maximum(coat(v)*lit*1.72,0),.98),0,1)
de,dr=many(ear,v),many(rest,v); hang=ss(.02,-.03,de-dr)*ss(.3,-.55,v[:,1])
def octa(n): p=n[:,:2]/np.abs(n).sum(-1,keepdims=True); w=(1-np.abs(p[:,::-1]))*np.where(p>=0,1,-1); return np.where(n[:,2:3]<0,w,p)
# neighbours in the file stay neighbours on the head: it compresses better and draws faster
order=np.lexsort((t.min(1),)); t=t[order]; seen=np.full(len(v),-1); k=0
for i in t.reshape(-1):
    if seen[i]<0: seen[i]=k; k+=1
t=seen[t]; back=np.empty(k,int); back[seen[seen>=0]]=np.nonzero(seen>=0)[0]; v,n,tone,hang=v[back],n[back],tone[back],hang[back]
assert len(v)<65536; rec=np.zeros(len(v),dtype=[("p","<i2",3),("n","i1",2),("t","u1"),("h","u1")])
rec["p"]=np.round(v/1.5*32767); rec["n"]=np.round(octa(n)*127); rec["t"]=np.round(tone*255); rec["h"]=np.round(hang*255)
out=np.array([len(v),t.size],"<u4").tobytes()+rec.tobytes()+t.astype("<u2").tobytes(); open(sys.argv[1],"wb").write(out)
import gzip; print("mesh",len(v),"points",len(t),"faces",len(out)//1024,"KB, compressed",len(gzip.compress(out,9))//1024,"KB")
