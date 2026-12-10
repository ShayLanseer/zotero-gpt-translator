"""Move text underlines with their translation; never keep orphan source rules."""
from collections import Counter
import html
import re


def signature(d):
    return repr((d['items'], d.get('color'), d.get('fill'), d.get('width')))


def detect(page, api):
    f = api.fitz
    state = f.TOOLS.set_small_glyph_heights()
    try:
        f.TOOLS.set_small_glyph_heights(True)
        lines = []
        for bi, b in enumerate(page.get_text('rawdict')['blocks']):
            if b['type'] != 0: continue
            for li, line in enumerate(b['lines']):
                chars = [(f'p{page.number+1}-b{bi}-l{li}-s{si}', sp['size'], c)
                         for si, sp in enumerate(line['spans']) for c in sp['chars']]
                lines.append(chars)
        result = []
        for drawing_index, drawing in enumerate(page.get_drawings()):
            for op_index, op in enumerate(drawing['items']):
                if op[0] == 'l':
                    a, b = op[1:3]
                    if abs(a.y-b.y) > .1: continue
                    x0, x1, y = min(a.x,b.x), max(a.x,b.x), (a.y+b.y)/2
                elif op[0] == 're' and drawing.get('fill') is not None and op[1].height <= 1.5:
                    x0, x1, y = op[1].x0, op[1].x1, (op[1].y0+op[1].y1)/2
                else: continue
                if x1-x0 < 2: continue
                matches = []
                for line in lines:
                    selected = [(key,size,c) for key,size,c in line
                                if x0-.5 <= (c['bbox'][0]+c['bbox'][2])/2 <= x1+.5
                                and -.1 <= y-c['origin'][1] <= size*.45]
                    while selected and not selected[0][2]['c'].strip(): selected.pop(0)
                    while selected and not selected[-1][2]['c'].strip(): selected.pop()
                    if selected and abs(selected[0][2]['bbox'][0]-x0)<1.5 and abs(selected[-1][2]['bbox'][2]-x1)<1.5:
                        matches.append(selected)
                if not matches: continue  # e.g. a table rule extending beyond its text
                if len(matches)!=1:
                    continue  # Ambiguous geometry is not evidence of text emphasis.
                if drawing.get('layer') or drawing.get('closePath') or (op[0]=='l' and drawing.get('fill') is not None):
                    continue  # Closed/filled contours are diagram structure, not loose rules.
                if op[0]=='l' and any(other[0]=='l' and any(abs(pt.x-end.x)<.1 and abs(pt.y-end.y)<.1
                        for pt in other[1:3] for end in op[1:3])
                        for n,other in enumerate(drawing['items']) if n!=op_index):
                    continue  # Connected grid/diagram edges must remain native.
                if abs(matches[0][0][2]['origin'][1] - matches[0][-1][2]['origin'][1]) > .5:
                    continue
                selected=matches[0]
                result.append({'id':f'u{len(result)+1}', 'text':''.join(c['c'] for _,_,c in selected),
                               'source_ids':list(dict.fromkeys(key for key,_,c in selected if c['c'].strip())),
                               'bbox':[x0,y-.02,x1,y+.02], 'color':list(drawing.get('color') or drawing.get('fill') or (0,0,0)),
                               'width':max(.2,drawing.get('width') or .4), 'signature':signature(drawing),
                               'drawing_index':drawing_index, 'op_index':op_index})
        # Underline annotations also carry old coordinates. Fail closed until mapped.
        if any(a.type[0] == f.PDF_ANNOT_UNDERLINE for a in (page.annots() or [])):
            raise ValueError('原页含下划线批注，需先核实并迁移批注文字范围，不能保留旧坐标。')
        return result
    finally:
        f.TOOLS.set_small_glyph_heights(state)


def checked(page, items, api):
    found=detect(page,api); by_id={u['id']:u for u in found}; used={}; affected=[]
    for u in found:
        touched=[i for i in items if set(i['source_ids']) & set(u['source_ids'])]
        if touched:
            if len(touched)!=1 or not set(u['source_ids'])<=set(touched[0]['source_ids']):
                raise ValueError('一条下划线跨越多个译文段落，需合并或显式拆分映射。')
            affected.append(u)
    for item in items:
        ranges=[]
        for mark in item.get('underlines',[]):
            uid=mark.get('source'); start,end=mark.get('start'),mark.get('end')
            if uid not in by_id or uid in used or by_id[uid] not in affected:
                raise ValueError('下划线来源未知、重复或不属于翻译区域。')
            if not set(by_id[uid]['source_ids'])<=set(item['source_ids']):
                raise ValueError('下划线映射到了错误的译文段落。')
            if not isinstance(start,int) or not isinstance(end,int) or not 0<=start<end<=len(item['text']) or item['text'][start:end]!=mark.get('text'):
                raise ValueError('下划线译文区间无效或文字不匹配。')
            if any(start<b and a<end for a,b in ranges) or any(start<m.end() and m.start()<end for m in re.finditer(r'\{\{math:[^}]+\}\}',item['text'])):
                raise ValueError('下划线区间重叠或涉及公式图片，需核实拆分。')
            ranges.append((start,end)); used[uid]=mark
    if set(used)!={u['id'] for u in affected}:
        raise ValueError('正文下划线缺少对应译文映射；请补齐 underlines 后生成，禁止沿用原坐标。')
    return affected


def _remove_paths(page, affected, api):
    f=api.fitz;drawings=page.get_drawings();groups={}
    for u in affected:
        index=u['drawing_index']
        if index>=len(drawings) or signature(drawings[index])!=u['signature']:
            raise ValueError('原页路径已变化，需重新识别下划线。')
        groups.setdefault(index,set()).add(u['op_index'])
    for u in affected:
        r=f.Rect(u['bbox']);x=(r.x0+r.x1)/2;y=(r.y0+r.y1)/2
        page.add_redact_annot((x-.01,y-.01,x+.01,y+.01),fill=False,cross_out=False)
    page.apply_redactions(images=0,graphics=2,text=1)
    # MuPDF removes intersecting subpaths while keeping independent subpaths
    # in the same paint operation. Check the residual operations and all styles,
    # rather than assuming an entire compound drawing must disappear.
    def operations(paths, exclusions=None):
        result=Counter()
        for n,d in enumerate(paths):
            style=tuple((key,repr(d.get(key))) for key in ('type','color','fill','width','lineCap','lineJoin','dashes','closePath','even_odd','stroke_opacity','fill_opacity','layer'))
            for k,op in enumerate(d['items']):
                if exclusions and k in exclusions.get(n,set()):continue
                result[(repr(op),style)]+=1
        return result
    if operations(page.get_drawings())!=operations(drawings,groups):
        raise ValueError('下划线处理触及其他路径，停止以免误删图形。')


def remove(page, affected, api):
    if not affected:return
    f=api.fitz;text=page.get_text('rawdict');images=page.get_images(full=True)
    # Verify on a disposable copy before touching the actual output page.
    with f.open(stream=page.parent.tobytes(),filetype='pdf') as scratch:
        candidate=scratch[page.number]
        before=candidate.get_pixmap(matrix=f.Matrix(2,2),alpha=True)
        _remove_paths(candidate,affected,api)
        after=candidate.get_pixmap(matrix=f.Matrix(2,2),alpha=True)
        if candidate.get_text('rawdict')!=text or candidate.get_images(full=True)!=images:
            raise ValueError('下划线处理改变了原文字形或图片，停止生成。')
        if (before.width,before.height,before.n)!=(after.width,after.height,after.n):
            raise ValueError('下划线处理改变页面几何。')
        # Differences are allowed only within the removed stroke, including AA fringe.
        masks=[]
        for u in affected:
            rect=f.Rect(u['bbox']);rect=rect+(-u['width']/2-1,-u['width']/2-1,u['width']/2+1,u['width']/2+1)
            rect=rect*page.rotation_matrix*f.Matrix(2,2)
            masks.append(rect)
        a,b=before.samples,after.samples;stride=before.stride;channels=before.n
        for y in range(before.height):
            if a[y*stride:(y+1)*stride]==b[y*stride:(y+1)*stride]:continue
            for x in range(before.width):
                pos=y*stride+x*channels
                if a[pos:pos+channels]!=b[pos:pos+channels] and not any(r.x0<=x<=r.x1 and r.y0<=y<=r.y1 for r in masks):
                    raise ValueError('复合路径重建改变了下划线之外的像素，停止生成。')
    _remove_paths(page,affected,api)
    if page.get_text('rawdict')!=text or page.get_images(full=True)!=images:
        raise ValueError('下划线处理影响了其他文字或图片，停止生成。')


def markup(item, run_links, api):
    """Segment ranges so underlines and linked references can overlap safely."""
    text=item['text']; runs=sorted(item.get('runs',[]),key=lambda r:r['start']); marks=item.get('underlines',[])
    cursor=0
    for r in runs:
        if r['start']<cursor or not 0<=r['start']<r['end']<=len(text) or text[r['start']:r['end']]!=r['text'] or r.get('kind') not in {'citation','crossref','hyperlink'}:
            raise ValueError('引用区间重叠或与原文不符。')
        cursor=r['end']
    bounds=sorted({0,len(text)}|{v for r in runs+marks for v in (r['start'],r['end'])})
    parts=[]
    for a,b in zip(bounds,bounds[1:]):
        r=next((r for r in runs if r['start']<=a and b<=r['end']),None)
        u=next((u for u in marks if u['start']<=a and b<=u['end']),None)
        value=html.escape(text[a:b])
        if r or u:
            n=len(run_links)
            if n>=150: raise ValueError('单页引用和下划线标注数量过多。')
            color=((0xB02020 if r['kind']=='crossref' else 0x0060A0)+((n%40)<<8)+n//40) if r else 0x010101+((n%5)<<16)+(((n//5)%5)<<8)+n//25
            run_links[color]={'__underline':True,'target':r.get('link') if r else None} if u else r.get('link')
            value=f'<span style="color:#{color:06x}">{value}</span>'
        parts.append(value)
    return ''.join(parts).replace('\n','<br>')


def paint(page, run_links, api):
    seen=set(); count=0
    for b in page.get_text('dict')['blocks']:
        if b['type']!=0: continue
        for line in b['lines']:
            for s in line['spans']:
                entry=run_links.get(s['color'])
                if isinstance(entry,dict) and entry.get('__underline'):
                    # Use actual Story output baseline and width, including line wraps.
                    y=s['origin'][1]+max(.6,s['size']*.10)
                    rgb=tuple(((s['color']>>shift)&255)/255 for shift in (16,8,0))
                    page.draw_line((s['bbox'][0],y),(s['bbox'][2],y),color=rgb,width=max(.3,s['size']*.045))
                    seen.add(s['color']);count+=1
    return seen,count
