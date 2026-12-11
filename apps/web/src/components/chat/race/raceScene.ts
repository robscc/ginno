import * as THREE from "three";
import type { PlaceRider } from "./raceFlat";
import { INNER_PARKING, OUTER_PARKING, TRACK_COLORS, trackPoint, trackRadii, type Bike } from "./raceTrack";

// The scene shares geometry across riders and uses the same track coordinates as the 2D cover.
export function createRaceScene(canvas: HTMLCanvasElement) {
  const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.6));
  renderer.shadowMap.enabled = true;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.12;
  const scene = new THREE.Scene();
  scene.background = new THREE.Color("#dde5cc");
  const camera = new THREE.OrthographicCamera();
  camera.position.set(2.1, 17.1, 21.5);
  camera.lookAt(0, .38, 0);
  scene.add(new THREE.HemisphereLight("#fff8ec", "#d0d7ad", 1.8));
  const sun = new THREE.DirectionalLight("#fff0d4", 2.4);
  sun.position.set(-8, 18, 7);
  sun.castShadow = true;
  Object.assign(sun.shadow.camera, { left: -16, right: 16, top: 15, bottom: -15, far: 48 });
  sun.shadow.mapSize.set(1024, 1024);
  sun.shadow.normalBias = .025;
  scene.add(sun);

  const sphere = new THREE.SphereGeometry(1, 14, 10);
  const cube = new THREE.BoxGeometry(1, 1, 1);
  const rodGeo = new THREE.CylinderGeometry(1, 1, 1, 8);
  const disc = new THREE.CylinderGeometry(1, 1, 1, 128);
  const tire = new THREE.TorusGeometry(.4, .052, 8, 28);
  const materials = new Map<string, THREE.MeshStandardMaterial>();
  const geometries = [sphere, cube, rodGeo, disc, tire];
  const V = (x: number, y: number, z: number) => new THREE.Vector3(x, y, z);
  const up = V(0, 1, 0);
  const delta = V(0, 0, 0);
  type Paint = string | THREE.Material;

  function material(color: Paint): THREE.Material {
    if (typeof color !== "string") return color;
    let found = materials.get(color);
    if (!found) {
      found = new THREE.MeshStandardMaterial({ color, roughness: .86 });
      materials.set(color, found);
    }
    return found;
  }
  function mesh(parent: THREE.Object3D, geometry: THREE.BufferGeometry, color: Paint, x: number, y: number, z: number) {
    const value = new THREE.Mesh(geometry, material(color));
    value.position.set(x, y, z);
    value.castShadow = value.receiveShadow = true;
    parent.add(value);
    return value;
  }
  function ell(parent: THREE.Object3D, color: Paint, x: number, y: number, z: number, a: number, b: number, c: number) {
    const value = mesh(parent, sphere, color, x, y, z);
    value.scale.set(a, b, c);
    return value;
  }
  function box(parent: THREE.Object3D, color: Paint, x: number, y: number, z: number, a: number, b: number, c: number) {
    const value = mesh(parent, cube, color, x, y, z);
    value.scale.set(a, b, c);
    return value;
  }
  function group(parent: THREE.Object3D, x: number, y: number, z: number) {
    const value = new THREE.Group();
    value.position.set(x, y, z);
    parent.add(value);
    return value;
  }
  function align(object: THREE.Mesh, a: THREE.Vector3, b: THREE.Vector3, radius: number) {
    delta.subVectors(b, a);
    object.scale.set(radius, delta.length(), radius);
    object.quaternion.setFromUnitVectors(up, delta.normalize());
    object.position.addVectors(a, b).multiplyScalar(.5);
  }
  function rod(parent: THREE.Object3D, color: Paint, a: THREE.Vector3, b: THREE.Vector3, radius: number) {
    const value = mesh(parent, rodGeo, color, 0, 0, 0);
    align(value, a, b, radius);
    return value;
  }
  function layer(lane: number, color: string, top: number, height = .013, shadow = false) {
    const radius = trackRadii(lane);
    const value = mesh(scene, disc, color, 0, top - height / 2, 0);
    value.scale.set(radius.x, height, radius.z);
    value.castShadow = shadow;
  }

  box(scene, "#d8e2c5", 0, -.57, 0, 200, .12, 200).castShadow = false;
  layer(3.70, "#8e9f75", -.04, .47, true);
  layer(3.68, "#b2c099", 0, .05);
  layer(3.53, "#cbbd96", .014);
  layer(2.67, "#e7cc9e", .029);
  layer(2.54, "#ab604b", .044);
  layer(1.50, "#b86d51", .055);
  layer(.50, "#ae654c", .066);
  layer(-.51, "#e8cea1", .075);
  layer(-.73, "#c0c49f", .083);
  layer(-1.45, "#94ad7c", .094);

  for (const lane of [.5, 1.5, INNER_PARKING, OUTER_PARKING]) {
    const segments = lane < 0 ? 55 : 76;
    for (let index = 0; index < segments; index += 1) {
      const point = trackPoint(index * Math.PI * 2 / segments, lane);
      const stripe = box(scene, "#f2d8ae", point.x, .100, point.z, .30, .003, .035);
      stripe.rotation.y = point.yaw;
      stripe.castShadow = false;
    }
  }
  for (let column = 0; column < 14; column += 1) {
    for (let row = 0; row < 3; row += 1) {
      const tile = trackPoint(1.24 + .026 * row, -.43 + column * .218);
      const stripe = box(scene, (column + row) % 2 ? "#644842" : "#faf0d1", tile.x, .102, tile.z, .17, .003, .35);
      stripe.rotation.y = tile.yaw;
      stripe.castShadow = false;
    }
  }
  const trees = [[-10.9, -8.0, 2.1], [-11.7, -6.7, 1.55], [10.1, -8.0, 1.7], [11.3, -7.2, 2.15],
    [-3, .52, 1.12], [3.3, -.76, 1.35], [1.9, -1.30, .84]];
  trees.forEach(([x, z, height], index) => {
    rod(scene, "#806b51", V(x, .08, z), V(x, height, z), .095);
    ell(scene, index % 2 ? "#739365" : "#63865c", x - .16, height * .82, z, .50, height * .36, .48);
    ell(scene, "#9cae77", x + .21, height * .91, z + .09, .40, height * .27, .36);
  });

  const signCanvas = document.createElement("canvas");
  signCanvas.width = 512;
  signCanvas.height = 160;
  const ink = signCanvas.getContext("2d")!;
  ink.fillStyle = "#3b543e";
  ink.fillRect(0, 0, 512, 160);
  ink.strokeStyle = "#aeba91";
  ink.lineWidth = 3;
  ink.strokeRect(12, 12, 488, 136);
  ink.fillStyle = "#fff2d6";
  ink.font = "italic 97px Georgia, serif";
  ink.textBaseline = "middle";
  ink.textAlign = "center";
  ink.fillText("Ginno", 256, 80);
  const signTexture = new THREE.CanvasTexture(signCanvas);
  signTexture.colorSpace = THREE.SRGBColorSpace;
  const sign = new THREE.Mesh(new THREE.PlaneGeometry(3.7, 1.16), new THREE.MeshBasicMaterial({ map: signTexture }));
  sign.position.set(0, .97, -.37);
  scene.add(sign);
  box(scene, "#806e51", -1.64, .46, -.39, .10, .85, .12);
  box(scene, "#806e51", 1.64, .46, -.39, .10, .85, .12);

  const skinPalette = ["#e3b88f", "#ce9674", "#efc59f", "#c59470", "#dfb283", "#ebc1a3"];
  function makeRider(index: number) {
    const body = group(scene, 0, .11, 0);
    const paint = new THREE.MeshStandardMaterial({ roughness: .86 });
    const dark = "#33413c", metal = "#bdc0ac", skin = skinPalette[index % skinPalette.length];
    const rear = V(-.72, .45, 0), front = V(.74, .45, 0), crank = V(-.04, .48, 0);
    const seat = V(-.33, 1.15, 0), stem = V(.55, 1.04, 0);
    const wheels = [rear, front].map(hub => {
      const wheel = group(body, hub.x, hub.y, 0);
      mesh(wheel, tire, dark, 0, 0, 0);
      for (let i = 0; i < 4; i += 1) {
        const angle = Math.PI * i / 4;
        const tip = V(.39 * Math.cos(angle), .39 * Math.sin(angle), 0);
        rod(wheel, metal, tip, tip.clone().negate(), .015);
      }
      return wheel;
    });
    for (const [a, b] of [[rear, seat], [rear, crank], [crank, seat], [crank, stem], [seat, stem], [stem, front]]) {
      rod(body, paint, a, b, .045);
    }
    ell(body, dark, -.33, 1.18, 0, .22, .064, .14);
    rod(body, dark, stem, V(.61, 1.34, 0), .034);
    rod(body, dark, V(.61, 1.34, -.28), V(.61, 1.34, .28), .037);
    ell(body, paint, -.09, 1.56, 0, .29, .44, .25).rotation.z = -.45;
    const head = group(body, .13, 2.04, 0);
    ell(head, skin, 0, 0, 0, .265, .29, .26);
    ell(head, paint, -.025, .15, 0, .32, .195, .285);
    ell(head, "#f9efd4", -.025, .305, 0, .23, .055, .047);
    const legs = [-1, 1].map(side => {
      const z = .265 * side;
      const elbow = V(.25, 1.46, z);
      rod(body, paint, V(.06, 1.72, z), elbow, .095);
      rod(body, skin, elbow, V(.61, 1.34, z), .069);
      ell(head, dark, .205, .014, side * .165, .027, .039, .026);
      const hip = V(-.31, 1.26, z), knee = V(0, 1, z), foot = V(.1, .57, z);
      return { side, hip, knee, foot, pivot: V(crank.x, crank.y, z),
        thigh: rod(body, dark, hip, knee, .10), shin: rod(body, skin, knee, foot, .073),
        shoe: ell(body, "#f9efd4", 0, 0, 0, .145, .066, .078) };
    });
    return { body, paint, head, wheels, legs, phase: index * 1.2 };
  }
  const actors: ReturnType<typeof makeRider>[] = [];
  const ring = new THREE.Mesh(new THREE.RingGeometry(1.12, 1.21, 40), new THREE.MeshBasicMaterial({ color: "#fff2c5", side: THREE.DoubleSide }));
  ring.rotation.x = -Math.PI / 2;
  scene.add(ring);
  const anchor = V(0, 0, 0);
  let width = 1;
  let height = 1;

  return {
    resize(w: number, h: number) {
      width = w;
      height = h;
      const aspect = width / height;
      const viewHeight = Math.max(18.8, 31 / aspect);
      Object.assign(camera, { left: -viewHeight * aspect / 2, right: viewHeight * aspect / 2,
        top: viewHeight / 2, bottom: -viewHeight / 2, near: .1, far: 100 });
      camera.updateProjectionMatrix();
      camera.updateMatrixWorld();
      renderer.setSize(w, h, false);
    },
    draw(bikes: readonly Bike[], selected: string | undefined, place: PlaceRider) {
      ring.visible = false;
      while (actors.length < bikes.length) actors.push(makeRider(actors.length));
      actors.forEach((actor, index) => {
        const bike = bikes[index];
        actor.body.visible = Boolean(bike);
        if (!bike) return;
        actor.body.position.set(bike.pose.x, .115, bike.pose.z);
        actor.body.rotation.y = bike.pose.yaw;
        actor.body.scale.setScalar(bike.scale);
        actor.paint.color.set(TRACK_COLORS[bike.state]);
        actor.head.rotation.z = bike.state === "waiting" ? .21 : 0;
        actor.phase -= bike.distance * 2.65 / bike.scale;
        for (const wheel of actor.wheels) wheel.rotation.z -= bike.distance / .452 / bike.scale;
        for (const leg of actor.legs) {
          const { foot, hip, knee, pivot } = leg;
          const phase = actor.phase + (leg.side === -1 ? Math.PI : 0);
          foot.set(pivot.x + .195 * Math.cos(phase), pivot.y + .195 * Math.sin(phase), pivot.z);
          const dx = foot.x - hip.x, dy = foot.y - hip.y;
          const reach = Math.hypot(dx, dy);
          const bend = Math.sqrt(Math.max(0, .53 ** 2 - reach ** 2 / 4));
          knee.set((hip.x + foot.x) / 2 - dy * bend / reach, (hip.y + foot.y) / 2 + dx * bend / reach, hip.z);
          align(leg.thigh, hip, knee, .10);
          align(leg.shin, knee, foot, .073);
          leg.shoe.position.copy(foot);
        }
        if (bike.id === selected) {
          ring.visible = true;
          ring.position.set(bike.pose.x, .108, bike.pose.z);
          ring.scale.setScalar(bike.scale);
        }
        anchor.set(bike.pose.x, 2.69 * bike.scale + .115, bike.pose.z).project(camera);
        place(bike.id, (anchor.x + 1) * width / 2, (1 - anchor.y) * height / 2);
      });
      renderer.render(scene, camera);
    },
    dispose() {
      for (const geometry of geometries) geometry.dispose();
      for (const paint of materials.values()) paint.dispose();
      for (const actor of actors) actor.paint.dispose();
      ring.geometry.dispose();
      ring.material.dispose();
      sign.geometry.dispose();
      sign.material.dispose();
      signTexture.dispose();
      sun.shadow.dispose();
      renderer.dispose();
      renderer.forceContextLoss();
    },
  };
}
