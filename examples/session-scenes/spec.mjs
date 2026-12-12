export const states = Object.freeze(['running','waiting','failed','finished','idle'])
const valid = (ok, msg) => { if (!ok) throw Error(msg) }

export async function load(id) {
  valid(/^[a-z][a-z0-9-]{0,47}$/.test(id), '目录名无效')
  const manifest = await (await fetch(`./${id}/manifest.json`)).json()
  valid(manifest.id === id && manifest.apiVersion === 1 && manifest.renderer === 'canvas2d'
    && manifest.entry === 'scene.mjs' && typeof manifest.name === 'string' && manifest.name.trim()
    && typeof manifest.version === 'string' && /^\d+\.\d+\.\d+$/.test(manifest.version)
    && Number.isInteger(manifest.maxActors) && manifest.maxActors >= 1 && manifest.maxActors <= 60,
    'manifest.json 不符合 v1')
  const { default: create } = await import(`./${id}/scene.mjs`)
  return { manifest, create }
}

export function check(manifest, create) {
  const canvas = document.createElement('canvas'), ctx = canvas.getContext('2d')
  for (const [width,height] of [[320,260],[960,480]]) {
    canvas.width = width
    canvas.height = height
    const scene = create(), seen = new Set()
    let actors
    scene.mount({ctx, place(id,x,y) {
      valid(actors.some(a => a.id === id) && !seen.has(id), '未知或重复角色 ' + id)
      valid(Number.isFinite(x) && Number.isFinite(y) && x >= 0 && x <= width && y >= 0 && y <= height, '坐标越界 ' + id)
      seen.add(id)
    }})
    try {
      scene.resize(width,height)
      for (const [i,n] of [0,1,1,1,1,1,manifest.maxActors,0].entries()) {
        actors = Object.freeze(Array.from({length:n}, (_,j) => Object.freeze({
          id:`a${j}`,number:j+1,state:states[(i+j)%5],selected:j===n-1,
        })))
        scene.update(actors)
        for (const dt of [0,0.033,0]) {
          seen.clear()
          scene.render(dt)
          valid(seen.size === n, `应上报 ${n} 个角色，实际 ${seen.size}`)
        }
      }
    } finally { scene.destroy() }
  }
}
