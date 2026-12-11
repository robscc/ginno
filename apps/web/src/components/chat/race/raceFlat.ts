import { INNER_PARKING, OUTER_PARKING, TRACK_COLORS, trackRadii, type Bike } from "./raceTrack";

export type PlaceRider = (id: string, x: number, y: number) => void;

export function resizeFlatCanvas(canvas: HTMLCanvasElement, width: number, height: number) {
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  canvas.getContext("2d")?.setTransform(ratio, 0, 0, ratio, 0, 0);
}

export function drawFlatTrack(
  ctx: CanvasRenderingContext2D, width: number, height: number,
  bikes: readonly Bike[], selected?: string, place?: PlaceRider,
) {
  const slope = .66;
  const unit = Math.min(width / 29.8, height / 15.7);
  const x = width / 2;
  const y = height / 2;
  ctx.clearRect(0, 0, width, height);

  const oval = (lane: number, color: string, dash = false) => {
    const radius = trackRadii(lane);
    ctx.beginPath();
    ctx.ellipse(x, y, radius.x * unit, radius.z * unit * slope, 0, 0, 2 * Math.PI);
    if (dash) {
      ctx.strokeStyle = color;
      ctx.lineWidth = Math.max(.7, unit * .05);
      ctx.setLineDash([unit * .55, unit * .29]);
      ctx.stroke();
      ctx.setLineDash([]);
    } else {
      ctx.fillStyle = color;
      ctx.fill();
    }
  };
  oval(3.67, "#9eaf87");
  oval(3.58, "#bcc9a1");
  oval(3.46, "#d4c7a0");
  oval(2.69, "#ead4a9");
  oval(2.55, "#a95f49");
  oval(1.5, "#b8755a");
  oval(.5, "#ae684f");
  oval(-.5, "#e5cda0");
  oval(-.71, "#c3c7a2");
  oval(-1.40, "#98ad7e");
  for (const lane of [.5, 1.5, OUTER_PARKING, INNER_PARKING]) oval(lane, "#f2d9af", true);

  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.font = `italic ${Math.max(11, unit * 1.4)}px Georgia, serif`;
  ctx.fillStyle = "#314531";
  ctx.fillText("Ginno", x, y);

  for (const bike of bikes) {
    const px = x + bike.pose.x * unit;
    const py = y + bike.pose.z * unit * slope;
    const riderSize = unit * bike.scale;
    ctx.save();
    ctx.translate(px, py);
    ctx.rotate(Math.atan2(-Math.sin(bike.pose.yaw) * slope, Math.cos(bike.pose.yaw)));
    if (selected === bike.id) {
      ctx.beginPath();
      ctx.ellipse(0, 0, riderSize * 1.27 + 2, riderSize * .58 + 2, 0, 0, Math.PI * 2);
      ctx.lineWidth = Math.max(1.4, riderSize * .09);
      ctx.strokeStyle = "#fff8dd";
      ctx.stroke();
    }
    ctx.lineCap = "round";
    ctx.lineWidth = Math.max(1.5, riderSize * .24);
    ctx.strokeStyle = "#303e38";
    ctx.beginPath();
    ctx.moveTo(-riderSize * .94, 0);
    ctx.lineTo(riderSize * .94, 0);
    ctx.stroke();
    ctx.fillStyle = TRACK_COLORS[bike.state];
    ctx.beginPath();
    ctx.ellipse(-riderSize * .12, 0, Math.max(2.2, riderSize * .59), Math.max(1.6, riderSize * .31), 0, 0, 2 * Math.PI);
    ctx.fill();
    ctx.fillStyle = "#fff1cb";
    ctx.beginPath();
    ctx.arc(riderSize * .31, 0, Math.max(1.2, riderSize * .17), 0, 2 * Math.PI);
    ctx.fill();
    ctx.restore();
    place?.(bike.id, px, py - Math.max(4, riderSize * .65));
  }
}
