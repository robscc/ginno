import { inspectCourier } from "./inspectCourier";
import { buildHull, courier } from "./courier";
import * as T from "three";
import { fleet, lanes, TAU, type OrbitActor } from "./orbitScene";

const noise = `
float hash(vec2 p){return fract(sin(dot(p,vec2(127.1,311.7)))*43758.5453);}
float clouds(vec2 p){
  vec2 i=floor(p), f=fract(p); f=f*f*(3.-2.*f);
  return mix(mix(hash(i),hash(i+vec2(1,0)),f.x),mix(hash(i+vec2(0,1)),hash(i+1.),f.x),f.y);
}
float mist(vec2 p){return .55*clouds(p)+.3*clouds(p*2.13)+.15*clouds(p*5.7);}`;

// Shader colours are authored directly in display space.
const globe = new T.ShaderMaterial({
  vertexShader: `varying vec3 p,n;
    void main(){p=position; n=normalMatrix*normal; gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
  fragmentShader: `varying vec3 p,n; ${noise}
    void main(){
      vec3 N=normalize(n);
      float sun=dot(N,normalize(vec3(-.84,.48,-.22)));
      vec2 q=vec2(p.x+.45*p.z,p.y);
      float flow=mist(q*vec2(4.,14.))-.5;
      float lat=p.y+.018*flow+.009*sin(q.x*7.+q.y*16.);
      float fine=mist(vec2(q.x*3.,lat*98.));
      float band=mist(vec2(q.x*.36,lat*8.))+.24*(fine-.5);
      vec3 col=mix(vec3(.52,.25,.16),vec3(1.15,.92,.68),smoothstep(.16,.79,band));
      col=mix(col,vec3(.86,.9,.88),.36*smoothstep(.32,.73,abs(lat)));
      float rim=1.-clamp(N.z,0.,1.);
      float light=smoothstep(-.12,.8,sun);
      col*=.052+.97*light;
      col+=vec3(.018,.037,.071)*(1.-light);
      col+=vec3(1.,.69,.4)*pow(rim,3.)*(.12+.72*light);
      col+=vec3(.23,.43,.68)*pow(rim,6.)*(1.-light);
      gl_FragColor=vec4(col,1.);
    }`,
});

function sky() {
  const mesh = new T.Mesh(
    new T.PlaneGeometry(2, 2),
    new T.ShaderMaterial({
      depthTest: false,
      depthWrite: false,
      vertexShader: `varying vec2 v; void main(){ v=uv; gl_Position=vec4(position.xy,1.,1.); }`,
      fragmentShader: `varying vec2 v; ${noise}
      void main(){
        vec2 q=v-.5;
        float f=mist(v*5.);
        float arm=exp(-6.*abs(q.y-.46*q.x+.45*(f-.5)));
        vec3 haze=mix(vec3(.17,.28,.39),vec3(.45,.23,.14),smoothstep(-.35,.45,q.x));
        vec3 col=vec3(.009,.019,.045)+haze*(.08+arm*f*f*.64);
        col+=vec3(.52,.28,.12)*exp(-10.*length(q-vec2(-.15,.14)));
        col*=1.-.94*dot(q,q);
        gl_FragColor=vec4(col,1.);
      }`,
    }),
  );
  mesh.frustumCulled = false;
  mesh.renderOrder = -10;
  return mesh;
}

export function createSystem(compact: boolean) {
  const world = new T.Scene();
  const camera = new T.OrthographicCamera(-6, 6, 4, -4, 0.1, 100);
  camera.position.z = 20;
  const plane = new T.Group();
  plane.rotation.set(1.04, 0, 0.34, "ZXY");
  world.add(sky(), plane, new T.HemisphereLight(0xc9edff, 0x645294, 1.7));
  const sun = new T.DirectionalLight(0xffecd0, 3.2);
  sun.position.set(-6, 5, 3);
  world.add(sun);
  const planet = new T.Mesh(new T.SphereGeometry(1, 72, 48), globe.clone());
  planet.scale.setScalar(1.91);
  planet.rotation.z = 0.34;
  world.add(planet);
  const atmosphere = new T.Mesh(
    new T.SphereGeometry(2.22, 64, 40),
    new T.ShaderMaterial({
      transparent: true,
      depthWrite: false,
      blending: T.AdditiveBlending,
      side: T.BackSide,
      vertexShader: `varying vec3 n; void main(){n=normalMatrix*normal;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
      fragmentShader: `varying vec3 n; void main(){gl_FragColor=vec4(1.,.54,.27,.48*pow(abs(n.z)*2.,5.)*max(0.,n.x-.48*n.y));}`,
    }),
  );
  world.add(atmosphere);
  const rings = new T.Mesh(
    new T.RingGeometry(2.11, 3.17, 192),
    new T.ShaderMaterial({
      transparent: true,
      depthWrite: false,
      side: T.DoubleSide,
      vertexShader: `varying vec2 p; void main(){p=position.xy;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
      fragmentShader: `varying vec2 p; void main(){
      float r=length(p);
      float thread=.63+.18*sin(186.*r)+.09*cos(317.*r)+.08*sin(57.*r);
      float gap=smoothstep(.022,.029,abs(r-2.83))*smoothstep(.004,.01,abs(r-3.07));
      float density=smoothstep(2.11,2.53,r)*(1.-smoothstep(3.13,3.17,r));
      float shade=mix(.11,1.,smoothstep(.84,1.2,abs(p.y+.24*p.x))+step(p.x,0.));
      vec3 tint=mix(vec3(.62,.51,.44),vec3(1.,.86,.64),smoothstep(2.24,2.62,r));
      gl_FragColor=vec4(tint*min(1.,shade),gap*thread*density*(1.-.28*step(2.84,r)));
    }`,
    }),
  );
  plane.add(rings);
  let seed = 7123;
  const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  for (const layer of [0, 1, 2]) {
    const points = Array.from(
      { length: 2900 >> (layer * 2) },
      () => new T.Vector3((random() - 0.5) * 25, (random() - 0.5) * 17, -8 - random() * 3),
    );
    world.add(
      new T.Points(
        new T.BufferGeometry().setFromPoints(points),
        new T.PointsMaterial({
          color: [0x53677a, 0xbde8ff, 0xffecd2][layer],
          size: 1 + layer,
          sizeAttenuation: false,
        }),
      ),
    );
  }
  const rocks = new T.InstancedMesh(
    new T.IcosahedronGeometry(1),
    new T.MeshStandardMaterial({ color: 0xdabb98 }),
    compact ? 80 : 720,
  );
  const pebble = new T.Object3D();
  for (let i = 0; i < rocks.count; i++) {
    const theta = random() * TAU,
      r = 3.19 + random() * 0.09;
    pebble.position.set(r * Math.cos(theta), r * Math.sin(theta), (random() - 0.5) * 0.15);
    pebble.scale.setScalar(0.003 + random() ** 6 * 0.019);
    pebble.rotation.set(theta, theta * 3, theta * 7);
    pebble.updateMatrix();
    rocks.setMatrixAt(i, pebble.matrix);
  }
  plane.add(rocks);
  for (const r of lanes) {
    const path = new T.EllipseCurve(0, 0, r, r).getPoints(192);
    plane.add(
      new T.Line(
        new T.BufferGeometry().setFromPoints(path),
        new T.LineBasicMaterial({ color: 0xa5bed1, transparent: true, opacity: 0.26 }),
      ),
    );
  }
  const trails = Array.from({ length: 12 }, () => {
    const points = Array.from({ length: 64 }, (_, i) => new T.Vector3(Math.cos(-i * 0.008), Math.sin(-i * 0.008), 0));
    const geo = new T.BufferGeometry().setFromPoints(points);
    geo.setAttribute(
      "color",
      new T.Float32BufferAttribute(
        points.flatMap((_, i) => [0.2, 0.92, 1].map((c) => c * (1 - i / 64) ** 3)),
        3,
      ),
    );
    const tail = new T.Line(
      geo,
      new T.LineBasicMaterial({
        vertexColors: true,
        transparent: true,
        blending: T.AdditiveBlending,
        depthWrite: false,
      }),
    );
    plane.add(tail);
    return tail;
  });
  const hull = buildHull();
  const ships = Array.from({ length: 12 }, () => courier(plane, hull));
  const point = new T.Vector3();
  let layout: ReturnType<typeof fleet> = [];
  let width = 0,
    height = 0,
    clock = 0;
  return {
    world,
    camera,
    resize(w: number, h: number) {
      width = w;
      height = h;
      const unit = Math.min(w / 11.3, h / 7.3);
      camera.right = w / (2 * unit);
      camera.left = -camera.right;
      camera.top = h / (2 * unit);
      camera.bottom = -camera.top;
      camera.updateProjectionMatrix();
    },
    update(actors: readonly OrbitActor[]) {
      layout = fleet(actors);
    },
    advance(dt: number, place: (id: string, x: number, y: number) => void) {
      clock += dt;
      planet.rotation.y = clock * 0.045;
      rocks.rotation.z = clock * 0.063;
      camera.updateMatrixWorld();
      ships.forEach(({ ship, beacon, halo, jet }, i) => {
        const a = layout[i];
        ship.visible = !!a;
        trails[i].visible = !!a?.speed;
        if (!a) return;
        const angle = a.phase + a.speed * clock;
        ship.position.set(
          Math.cos(angle) * a.radius,
          Math.sin(angle) * a.radius,
          a.state === "waiting" ? 0.13 * Math.sin(clock * 2) : 0,
        );
        ship.rotation.z = angle;
        ship.rotation.y = a.speed ? 0.22 * Math.sin(angle) : 0;
        trails[i].scale.setScalar(a.radius);
        trails[i].rotation.z = angle - 0.13;
        ship.scale.setScalar(compact ? 1.5 : a.selected ? 1.19 : 1.02);
        beacon.color.set(lights[a.state]);
        halo.visible = a.selected;
        jet.visible = !!a.speed;
        jet.scale.y = 1 + 0.16 * Math.sin(13 * clock + i);
        ship.getWorldPosition(point).project(camera);
        place(a.id, ((1 + point.x) * width) / 2, ((1 - point.y) * height) / 2);
      });
    },
    dispose() {
      rocks.dispose();
      hull.dispose();
      const materials = new Set<T.Material>();
      world.traverse((node) => {
        if (node instanceof T.Mesh || node instanceof T.Line || node instanceof T.Points) {
          if (node.geometry !== hull) node.geometry.dispose();
          materials.add(node.material);
        }
      });
      materials.forEach((m) => m.dispose());
      world.clear();
    },
  };
}

const lights = { running: 0x63ffea, waiting: 0xffbe54, failed: 0xff5069, finished: 0x80aaff, idle: 0xa0a7c6 };
export function createOrbitRenderer(canvas: HTMLCanvasElement, compact: boolean) {
  const renderer = new T.WebGLRenderer({ canvas, antialias: true, powerPreference: "low-power" });
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 1.6));
  const system = createSystem(compact);
  let inspection: ReturnType<typeof inspectCourier> | undefined;
  let focus: OrbitActor | undefined;
  return {
    update(actors: readonly OrbitActor[]) {
      focus = actors.find((a) => a.selected) ?? actors[0];
      system.update(actors);
    },
    inspect(enabled: boolean) {
      if (enabled && !compact) inspection ??= inspectCourier(renderer);
      else {
        inspection?.dispose();
        inspection = undefined;
      }
    },
    resize(w: number, h: number) {
      renderer.setSize(w, h, false);
      system.resize(w, h);
      inspection?.resize(w, h);
    },
    draw(dt: number, place: (id: string, x: number, y: number) => void) {
      if (inspection) {
        inspection.draw(dt, lights[focus?.state ?? "idle"], focus?.state === "running");
        return;
      }
      system.advance(dt, place);
      renderer.render(system.world, system.camera);
    },
    destroy() {
      inspection?.dispose();
      system.dispose();
      renderer.dispose();
    },
  };
}
