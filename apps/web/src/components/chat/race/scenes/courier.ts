import * as T from "three";
import { mergeGeometries } from "three/examples/jsm/utils/BufferGeometryUtils.js";

// Kestrel orbital courier. Local +Y is forward, +Z is dorsal.
export function buildHull() {
  const parts: T.BufferGeometry[] = [];
  const bone = 0xdedbce,
    steel = 0x7c8691,
    seam = 0x222b36,
    rust = 0xae4023,
    brass = 0xc68c4a;
  function part(g: T.BufferGeometry, color: number, x = 0, y = 0, z = 0, angle = 0) {
    const mesh = g.index ? g.toNonIndexed() : g;
    mesh.rotateZ(angle).translate(x, y, z);
    const c = new T.Color(color),
      rgb = [];
    for (let i = 0; i < mesh.attributes.position.count; i++) rgb.push(c.r, c.g, c.b);
    mesh.setAttribute("color", new T.Float32BufferAttribute(rgb, 3));
    mesh.deleteAttribute("uv");
    parts.push(mesh);
  }
  function box(c: number, x: number, y: number, z: number, w: number, l: number, h: number, a = 0) {
    part(new T.BoxGeometry(w, l, h), c, x, y, z, a);
  }
  // Chamfered bulkheads, including the sloping sides of the cabin.
  function loft(c: number, stations: number[][]) {
    const vertices: number[] = [];
    const rings = stations.map(([y, w, z, h]) =>
      [
        [-0.64, 1],
        [-1, 0.32],
        [-1, -0.5],
        [-0.58, -1],
        [0.58, -1],
        [1, -0.5],
        [1, 0.32],
        [0.64, 1],
      ].map(([a, b]) => [a * w, y, z + b * h]),
    );
    rings.forEach((r, k) =>
      r.forEach((v, i) => {
        const j = (i + 1) % 8,
          next = rings[k + 1];
        if (next) vertices.push(...v, ...next[i], ...next[j], ...v, ...next[j], ...r[j]);
        if (i > 0 && i < 7 && k === 0) vertices.push(...r[0], ...v, ...r[j]);
        if (i > 0 && i < 7 && !next) vertices.push(...r[0], ...r[j], ...v);
      }),
    );
    const g = new T.BufferGeometry();
    g.setAttribute("position", new T.Float32BufferAttribute(vertices, 3));
    g.computeVertexNormals();
    part(g, c);
  }
  loft(seam, [
    [-0.34, 0.17, 0, 0.065],
    [-0.12, 0.215, 0, 0.092],
    [0.23, 0.114, 0, 0.074],
    [0.52, 0.052, 0.018, 0.035],
  ]);
  loft(bone, [
    [-0.32, 0.163, 0.008, 0.072],
    [-0.11, 0.208, 0.008, 0.096],
    [0.14, 0.14, 0.015, 0.074],
  ]);
  loft(bone, [
    [0.146, 0.135, 0.015, 0.074],
    [0.38, 0.082, 0.014, 0.058],
    [0.51, 0.055, 0.014, 0.038],
  ]);
  loft(steel, [
    [0.515, 0.054, 0.014, 0.038],
    [0.55, 0.044, 0.014, 0.031],
  ]);
  loft(seam, [
    [-0.12, 0.093, 0.091, 0.025],
    [0.012, 0.101, 0.106, 0.063],
    [0.245, 0.059, 0.071, 0.02],
  ]);
  loft(0x28506a, [
    [-0.061, 0.081, 0.113, 0.026],
    [0.014, 0.087, 0.119, 0.046],
    [0.075, 0.081, 0.115, 0.034],
  ]);
  loft(0x39627c, [
    [0.084, 0.078, 0.11, 0.035],
    [0.223, 0.047, 0.079, 0.014],
  ]);
  box(brass, 0, 0.365, 0.078, 0.022, 0.158, 0.006);
  box(seam, 0, -0.215, 0.09, 0.139, 0.17, 0.033);
  for (let i = 0; i < 8; i++) box(steel, 0, -0.28 + 0.019 * i, 0.11, 0.117, 0.008, 0.011);
  for (const s of [-1, 1]) {
    // Thick swept shoulders, inset radiator wells, painted identification bands.
    box(seam, 0.293 * s, -0.105, -0.008, 0.39, 0.224, 0.046, -s * 0.51);
    box(bone, 0.293 * s, -0.102, 0.017, 0.385, 0.21, 0.026, -s * 0.51);
    box(rust, 0.383 * s, -0.152, 0.033, 0.075, 0.21, 0.007, -s * 0.51);
    box(steel, 0.47 * s, -0.2, 0.026, 0.056, 0.23, 0.041, -s * 0.51);
    box(seam, 0.314 * s, -0.115, 0.034, 0.065, 0.16, 0.012, -s * 0.51);
    for (let j = 0; j < 6; j++)
      box(steel, s * (0.284 + j * 0.012), -0.17 + j * 0.022, 0.042, 0.055, 0.009, 0.006, -s * 0.51);
    box(rust, 0.113 * s, 0.115, 0.076, 0.026, 0.19, 0.012, s * 0.252);
    box(steel, 0.113 * s, -0.205, 0.074, 0.055, 0.175, 0.04);
    for (let j = 0; j < 5; j++) box(j === 3 ? brass : seam, 0.114 * s, -0.26 + j * 0.024, 0.096, 0.037, 0.01, 0.007);
    const x = 0.222 * s;
    function barrel(color: number, y: number, r1: number, r2: number, l: number) {
      part(new T.CylinderGeometry(r1, r2, l, 20), color, x, y, 0.041);
    }
    barrel(seam, -0.128, 0.086, 0.088, 0.563);
    barrel(steel, 0.151, 0.042, 0.09, 0.072);
    barrel(seam, 0.188, 0.032, 0.033, 0.008);
    barrel(bone, 0.045, 0.091, 0.099, 0.14);
    barrel(rust, -0.045, 0.1, 0.1, 0.038);
    barrel(bone, -0.105, 0.098, 0.098, 0.075);
    for (let i = 0; i < 6; i++) barrel(i === 2 ? brass : steel, -0.159 - i * 0.021, 0.092, 0.092, 0.012);
    barrel(steel, -0.298, 0.091, 0.074, 0.066);
    barrel(seam, -0.368, 0.07, 0.098, 0.09);
    barrel(brass, -0.41, 0.099, 0.099, 0.011);
    barrel(seam, -0.419, 0.09, 0.09, 0.011);
    for (let i = 0; i < 10; i++) {
      const a = (i * Math.PI) / 5;
      box(steel, x + 0.083 * Math.cos(a), -0.365, 0.041 + 0.083 * Math.sin(a), 0.011, 0.078, 0.011);
    }
    box(steel, x, -0.033, 0.14, 0.043, 0.236, 0.012);
    box(seam, x, -0.03, 0.148, 0.022, 0.123, 0.008);
    box(brass, x + 0.048 * s, -0.196, 0.124, 0.009, 0.19, 0.009);
  }
  const hull = mergeGeometries(parts);
  parts.forEach((g) => g.dispose());
  return hull;
}

export function courier(plane: T.Group, hull: T.BufferGeometry) {
  const ship = new T.Group();
  plane.add(ship);
  const paint = new T.MeshStandardMaterial({ vertexColors: true, metalness: 0.31, roughness: 0.54 });
  // Small variations in the finish keep the armour from looking injection moulded.
  paint.onBeforeCompile = (shader) => {
    shader.vertexShader =
      "varying vec3 vLocal;\n" +
      shader.vertexShader.replace("#include <begin_vertex>", "#include <begin_vertex>\nvLocal=position;");
    shader.fragmentShader =
      "varying vec3 vLocal;\n" +
      shader.fragmentShader.replace(
        "#include <color_fragment>",
        `#include <color_fragment>
      vec3 p=floor(vLocal*750.);
      float dust=fract(sin(dot(p,vec3(11.82,49.7,27.4)))*4387.2);
      vec2 tile=fract(vLocal.xy*vec2(17.,11.));
      diffuseColor.rgb*=.84+.16*dust;
      if (dust>.975 && abs(vLocal.x)>.1) diffuseColor.rgb*=.49;
      if (min(tile.x,tile.y)<.016 && abs(vLocal.x)>.06) diffuseColor.rgb*=.64;
    `,
      );
  };
  ship.add(new T.Mesh(hull, paint));
  const beacon = new T.MeshBasicMaterial({ color: 0x76eeff });
  const glass = new T.MeshPhysicalMaterial({
    color: 0x143347,
    roughness: 0.15,
    metalness: 0.34,
    clearcoat: 1,
    clearcoatRoughness: 0.07,
  });
  const window = new T.Mesh(new T.SphereGeometry(1, 20, 12), glass);
  window.position.set(0, 0.066, 0.121);
  window.scale.set(0.065, 0.13, 0.044);
  window.rotation.x = -0.19;
  ship.add(window);
  const jet = new T.Group();
  jet.position.y = -0.425;
  ship.add(jet);
  const glow = new T.ShaderMaterial({
    transparent: true,
    depthWrite: false,
    blending: T.AdditiveBlending,
    side: T.DoubleSide,
    vertexShader: `varying float v;void main(){v=uv.y;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader: `varying float v;void main(){gl_FragColor=vec4(mix(vec3(.12,.35,1.),vec3(.45,1.,1.),v),.72*pow(v,2.6));}`,
  });
  for (const s of [-1, 1]) {
    const engine = new T.Mesh(new T.CylinderGeometry(0.065, 0.065, 0.008, 24), beacon);
    engine.position.set(s * 0.222, -0.427, 0.041);
    ship.add(engine);
    const tip = new T.Mesh(new T.BoxGeometry(0.018, 0.067, 0.014), beacon);
    tip.position.set(s * 0.49, -0.21, 0.052);
    ship.add(tip);
    const plume = new T.Mesh(new T.CylinderGeometry(0.062, 0.007, 0.43, 20, 1, true), glow);
    plume.position.set(0.222 * s, -0.215, 0.041);
    jet.add(plume);
  }
  const halo = new T.Mesh(new T.TorusGeometry(0.665, 0.008, 6, 80), beacon);
  ship.add(halo);
  return { ship, beacon, halo, jet };
}
