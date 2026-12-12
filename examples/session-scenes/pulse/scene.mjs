const colors = {running: '#64e7d2', waiting: '#ffce78', failed: '#ff858d', finished: '#9abaff', idle: '#aaaebe'}

export default function createScene() {
  let ctx, place, width, height, actors = [], time = 0
  return {
    mount(context) {
      ctx = context.ctx
      place = context.place
    },
    resize(w, h) { width = w; height = h },
    update(next) { actors = next },
    render(dt) {
      time += dt
      ctx.fillStyle = '#0a142b'
      ctx.fillRect(0, 0, width, height)
      const cols = Math.max(1, Math.ceil(Math.sqrt(actors.length * width / height)))
      const dx = width / cols, dy = height / Math.max(1, Math.ceil(actors.length / cols))
      const radius = Math.min(dx, dy) * 0.26
      actors.forEach(({ id, number, state, selected }, i) => {
        const cx = (i % cols + 0.5) * dx, cy = (Math.floor(i / cols) + 0.5) * dy
        const wave = state === 'running' ? (1 + Math.sin(time * 3 + number)) / 2 : 0
        const x = cx, y = cy
        ctx.beginPath()
        ctx.arc(cx, cy, radius * (0.7 + wave * 0.3), 0, Math.PI * 2)
        ctx.strokeStyle = selected ? '#ffffff' : '#374765'
        ctx.stroke()
        ctx.beginPath()
        ctx.arc(x, y, 6 + 3 * wave, 0, Math.PI * 2)
        ctx.fillStyle = colors[state]
        ctx.fill()
        place(id, x, y)
      })
    },
    destroy() { actors = []; ctx = place = null },
  }
}
