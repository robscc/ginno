import type { RaceState } from "./raceRoster";

const TAU = Math.PI * 2;
export const RIDERS_PER_PAGE = 18;
export const TRACK_LANES = [0, 1, 2] as const;
export const INNER_PARKING = -1.08;
export const OUTER_PARKING = 3.08;
export const TRACK_COLORS: Record<RaceState, string> = {
  running: "#217b61",
  waiting: "#be7a15",
  failed: "#b75152",
  finished: "#536fa0",
  idle: "#687867",
};

interface Point { x: number; z: number; yaw: number }
export interface TrackEntry { id: string; state: RaceState }
export interface Bike extends TrackEntry {
  scale: number;
  pose: Point;
  angle: number;
  lane: number;
  target: number;
  blend: number;
  speed: number;
  distance: number;
}

export function trackRadii(lane: number) {
  return { x: 7.55 + 1.68 * lane, z: 4.6 + 1.68 * lane };
}

export function trackPoint(angle: number, lane: number): Point {
  const radius = trackRadii(lane);
  const cos = Math.cos(angle);
  const sin = Math.sin(angle);
  return { x: radius.x * cos, z: radius.z * sin, yaw: -Math.atan2(radius.z * cos, -radius.x * sin) };
}

function parkingAngles(lane: number, count: number) {
  // Equal angular intervals around an oval crowd bikes into its tight corners.
  const steps = 180;
  const distances = [0];
  for (let index = 1; index <= steps; index += 1) {
    const a = trackPoint((index - 1) * TAU / steps, lane);
    const b = trackPoint(index * TAU / steps, lane);
    distances.push(distances[index - 1] + Math.hypot(b.x - a.x, b.z - a.z));
  }
  let segment = 0;
  return Array.from({ length: count }, (_, index) => {
    const target = distances[steps] * (index + .26) / count;
    while (distances[segment + 1] < target) segment += 1;
    const fraction = (target - distances[segment]) / (distances[segment + 1] - distances[segment]);
    return (segment + fraction) * TAU / steps;
  });
}

export function lineUp(entries: readonly TrackEntry[]): Bike[] {
  const running = entries.filter(entry => entry.state === "running").length;
  const waiting = entries.filter(entry => entry.state === "waiting").length;
  const parked = entries.length - running - waiting;
  const scale = Math.min(.84, 10 / Math.max(1, parked));
  const outer = parkingAngles(OUTER_PARKING, waiting);
  const inner = parkingAngles(INNER_PARKING, parked);
  const groups = Math.ceil(running / TRACK_LANES.length);
  let live = 0;
  let outerSlot = 0;
  let innerSlot = 0;
  return entries.map((entry, index) => {
    let lane: number;
    let angle: number;
    if (entry.state === "running") {
      lane = TRACK_LANES[live % TRACK_LANES.length];
      angle = .38 + Math.floor(live / TRACK_LANES.length) * TAU / groups + (lane - 1) * .10;
      live += 1;
    } else if (entry.state === "waiting") {
      lane = OUTER_PARKING;
      angle = outer[outerSlot++];
    } else {
      lane = INNER_PARKING;
      angle = inner[innerSlot++];
    }
    return { ...entry, scale, angle, lane, pose: trackPoint(angle, lane), target: lane, blend: 1,
      speed: [.34, .29, .33, .31, .28, .36][index % 6], distance: 0 };
  });
}

// Oriented bounds enclose both wheels and the rider, including during overtakes.
export function bikesOverlap(a: Point, b: Point, scale: number): boolean {
  const dx = b.x - a.x;
  const dz = b.z - a.z;
  if (dx * dx + dz * dz > 8 * scale * scale) return false;
  const ax = Math.cos(a.yaw), az = -Math.sin(a.yaw);
  const bx = Math.cos(b.yaw), bz = -Math.sin(b.yaw);
  const overlapOn = (x: number, z: number) => {
    const extentA = 1.27 * Math.abs(x * ax + z * az) + .44 * Math.abs(-x * az + z * ax);
    const extentB = 1.27 * Math.abs(x * bx + z * bz) + .44 * Math.abs(-x * bz + z * bx);
    return Math.abs(dx * x + dz * z) <= scale * (extentA + extentB);
  };
  return overlapOn(ax, az) && overlapOn(-az, ax) && overlapOn(bx, bz) && overlapOn(-bz, bx);
}

function clearance(bike: Bike, lane: number, others: readonly Bike[], backward = false) {
  let gap = TAU;
  for (const other of others) {
    if (other === bike || (other.lane !== lane && other.target !== lane)) continue;
    const offset = backward ? bike.angle - other.angle : other.angle - bike.angle;
    gap = Math.min(gap, (offset + TAU) % TAU);
  }
  return gap;
}

function advance(bike: Bike, others: readonly Bike[], dt: number) {
  const gap = clearance(bike, bike.lane, others);
  if (bike.lane === bike.target && gap < 1.34) {
    for (const target of [bike.lane + 1, bike.lane - 1]) {
      if (target < 0 || target > 2) continue;
      if (clearance(bike, target, others) > gap + .25 && clearance(bike, target, others, true) > .76) {
        bike.target = target;
        bike.blend = 0;
        break;
      }
    }
  }
  const angle = (bike.angle + bike.speed * dt) % TAU;
  const blend = Math.min(1, bike.blend + dt / 1.8);
  const ease = blend * blend * (3 - 2 * blend);
  const pose = trackPoint(angle, bike.lane + (bike.target - bike.lane) * ease);
  pose.yaw = -Math.atan2(pose.z - bike.pose.z, pose.x - bike.pose.x);
  if (others.some(other => other !== bike && bikesOverlap(pose, other.pose, bike.scale))) return;
  bike.distance += Math.hypot(pose.x - bike.pose.x, pose.z - bike.pose.z);
  Object.assign(bike, { angle, blend, pose });
  if (blend === 1) bike.lane = bike.target;
}

export function stepRace(bikes: readonly Bike[], seconds: number) {
  for (const bike of bikes) bike.distance = 0;
  const duration = Math.min(.075, Math.max(0, seconds));
  const steps = Math.ceil(duration * 120);
  const moving = bikes.filter(bike => bike.state === "running");
  for (let step = 0; step < steps; step += 1) {
    for (const bike of moving) advance(bike, bikes, duration / steps);
  }
}
