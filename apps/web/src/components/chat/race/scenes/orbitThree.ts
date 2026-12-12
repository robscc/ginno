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
      float sun=dot(N,normalize(vec3(-.75,.62,.32)));
      vec2 q=vec2(p.x+.55*p.z,p.y);
      float y=q.y+.056*(mist(q*6.)-.5)+.014*sin(q.x*13.+q.y*25.);
      float band=mist(vec2(q.x*2.,y*19.))+.09*sin(y*150.);
      vec3 col=mix(vec3(.14,.23,.56),vec3(.43,.87,.94),smoothstep(.16,.7,band));
      col=mix(col,vec3(1.,.82,.64),smoothstep(.57,.74,band+.09*cos(y*12.)));
      col*=.12+.98*smoothstep(-.22,.85,sun);
      col+=vec3(.32,.72,1.)*pow(1.-max(0.,N.z),3.)*(.55+sun*.45);
      gl_FragColor=vec4(col,1.);
    }`,
});

function sky() {
  const mesh = new T.Mesh(new T.PlaneGeometry(2, 2), new T.ShaderMaterial({
    depthTest: false, depthWrite: false,
    vertexShader: `varying vec2 v; void main(){ v=uv; gl_Position=vec4(position.xy,1.,1.); }`,
    fragmentShader: `varying vec2 v; ${noise}
      void main(){
        vec2 q=v-.5;
        float f=mist(v*5.);
        float arm=exp(-7.*abs(q.y-.38*q.x+.3*(f-.5)));
        vec3 haze=mix(vec3(.08,.38,.56),vec3(.41,.19,.57),v.x);
        vec3 col=vec3(.017,.032,.093)+haze*(.08+arm*f*.78)+vec3(.04,.14,.27)*exp(-11.*dot(q,q));
        gl_FragColor=vec4(col,1.);
      }`,
  }));
  mesh.frustumCulled = false;
  mesh.renderOrder = -10;
  return mesh;
}

export function createSystem(compact: boolean) {
  const world = new T.Scene();
  const camera = new T.OrthographicCamera(-6, 6, 4, -4, .1, 100);
  camera.position.z = 20;
  const plane = new T.Group();
  plane.rotation.set(.91, 0, .19, "ZXY");
  world.add(sky(), plane, new T.HemisphereLight(0xc9edff, 0x645294, 1.7));
  const sun = new T.DirectionalLight(0xffecd0, 3.2);
  sun.position.set(-6, 5, 3);
  world.add(sun);
  const planet = new T.Mesh(new T.SphereGeometry(1, 72, 48), globe.clone());
  planet.scale.setScalar(1.54);
  planet.rotation.z = .19;
  world.add(planet);
  const atmosphere = new T.Mesh(new T.SphereGeometry(1.74, 64, 40), new T.ShaderMaterial({
    transparent: true, depthWrite: false, blending: T.AdditiveBlending, side: T.BackSide,
    vertexShader: `varying vec3 n; void main(){n=normalMatrix*normal;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader: `varying vec3 n; void main(){gl_FragColor=vec4(.23,.59,1.,.45*pow(abs(n.z)*2.,3.));}`,
  }));
  world.add(atmosphere);
  const rings = new T.Mesh(new T.RingGeometry(1.85, 2.78, 192), new T.ShaderMaterial({
    transparent: true, depthWrite: false, side: T.DoubleSide,
    vertexShader: `varying vec2 p; void main(){p=position.xy;gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);}`,
    fragmentShader: `varying vec2 p; void main(){
      float r=length(p); float dust=.53+.12*sin(91.*r)+.09*sin(211.*r);
      float gap=smoothstep(.035,.053,abs(r-2.39));
      float shadow=mix(.16,1.,smoothstep(.45,1.55,abs(p.y+.65*p.x))+step(p.x,0.));
      vec3 tint=mix(vec3(.38,.61,.93),vec3(1.,.82,.62),smoothstep(1.9,2.5,r));
      gl_FragColor=vec4(tint*min(1.,shadow),gap*dust*smoothstep(1.85,2.15,r)*(1.-smoothstep(2.56,2.78,r)));
    }`,
  }));
  plane.add(rings);
  let seed = 7123;
  const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
  for (const layer of [0, 1, 2]) {
    const points = Array.from({ length: 1350 >> (layer * 2) }, () =>
      new T.Vector3((random() - .5) * 25, (random() - .5) * 17, -8 - random() * 3));
    world.add(new T.Points(new T.BufferGeometry().setFromPoints(points), new T.PointsMaterial({
      color: [0x758cc3, 0xbde8ff, 0xffecd2][layer], size: 1 + layer, sizeAttenuation: false,
    })));
  }
  const rocks = new T.InstancedMesh(new T.IcosahedronGeometry(1), new T.MeshStandardMaterial({color: 0x958ec0}), compact ? 80 : 720);
  const pebble = new T.Object3D();
  for (let i = 0; i < rocks.count; i++) {
    const theta = random() * TAU, r = 2.8 + random() * .26;
    pebble.position.set(r * Math.cos(theta), r * Math.sin(theta), (random() - .5) * .15);
    pebble.scale.setScalar(.008 + random() ** 4 * .043);
    pebble.rotation.set(theta, theta * 3, theta * 7);
    pebble.updateMatrix();
    rocks.setMatrixAt(i, pebble.matrix);
  }
  plane.add(rocks);
  for (const r of lanes) {
    const path = new T.EllipseCurve(0, 0, r, r).getPoints(192);
    plane.add(new T.Line(new T.BufferGeometry().setFromPoints(path), new T.LineBasicMaterial({color: 0x536f9c, transparent: true, opacity: .62})));
  }
  const ships = Array.from({length: 12}, () => spacecraft(plane));
  const point = new T.Vector3();
  let layout: ReturnType<typeof fleet> = [];
  let width = 0, height = 0, clock = 0;
  return {
    world, camera,
    resize(w: number, h: number) {
      width = w; height = h;
      const unit = Math.min(w / 11.8, h / 8.2);
      camera.right = w / (2 * unit); camera.left = -camera.right;
      camera.top = h / (2 * unit); camera.bottom = -camera.top;
      camera.updateProjectionMatrix();
    },
    update(actors: readonly OrbitActor[]) { layout = fleet(actors); },
    advance(dt: number, place: (id: string, x: number, y: number) => void) {
      clock += dt;
      planet.rotation.y = clock * .045;
      rocks.rotation.z = clock * .063;
      camera.updateMatrixWorld();
      ships.forEach(({ ship, beacon, halo, jet }, i) => {
        const a = layout[i];
        ship.visible = !!a;
        if (!a) return;
        const angle = a.phase + a.speed * clock;
        ship.position.set(Math.cos(angle) * a.radius, Math.sin(angle) * a.radius, a.state === "waiting" ? .13 * Math.sin(clock * 2) : 0);
        ship.rotation.z = angle;
        ship.scale.setScalar(compact ? 1.5 : a.selected ? 1.13 : 1);
        beacon.color.set(lights[a.state]);
        halo.visible = a.selected;
        jet.visible = !!a.speed;
        jet.scale.y = 1 + .16 * Math.sin(13 * clock + i);
        ship.getWorldPosition(point).project(camera);
        place(a.id, (1 + point.x) * width / 2, (1 - point.y) * height / 2);
      });
    },
    dispose() {
      rocks.dispose();
      const materials = new Set<T.Material>();
      world.traverse(node => {
        if (node instanceof T.Mesh || node instanceof T.Line || node instanceof T.Points) {
          node.geometry.dispose();
          materials.add(node.material);
        }
      });
      materials.forEach(m => m.dispose());
      world.clear();
    },
  };
}

const lights = {running: 0x63ffea, waiting: 0xffbe54, failed: 0xff5069, finished: 0x80aaff, idle: 0xa0a7c6};
function spacecraft(plane: T.Group) {
  const ship = new T.Group();
  plane.add(ship);
  const ceramic = new T.MeshStandardMaterial({color: 0xe6efff, roughness: .36, metalness: .18});
  const beacon = new T.MeshBasicMaterial({color: 0xffffff});
  const panel = new T.MeshStandardMaterial({color: 0x355698, metalness: .28});
  const body = new T.Mesh(new T.CapsuleGeometry(.118, .32, 5, 12), ceramic);
  ship.add(body);
  const cockpit = new T.Mesh(new T.SphereGeometry(.104, 12, 8), beacon);
  cockpit.position.set(0, .1, .08);
  ship.add(cockpit);
  for (const side of [-1, 1]) {
    const wing = new T.Mesh(new T.BoxGeometry(.26, .22, .043), panel);
    wing.position.set(side * .23, -.04, 0);
    ship.add(wing);
    const tip = new T.Mesh(new T.BoxGeometry(.046, .31, .066), beacon);
    tip.position.set(side * .36, -.04, 0);
    ship.add(tip);
  }
  const jet = new T.Mesh(new T.ConeGeometry(.072, .4, 12), beacon);
  jet.position.y = -.44;
  jet.rotation.z = Math.PI;
  const halo = new T.Mesh(new T.TorusGeometry(.48, .018, 6, 48), beacon);
  ship.add(jet, halo);
  return {ship, beacon, halo, jet};
}

export function createOrbitRenderer(canvas: HTMLCanvasElement, compact: boolean) {
  const renderer = new T.WebGLRenderer({canvas, antialias: true, powerPreference: "low-power"});
  renderer.setPixelRatio(Math.min(devicePixelRatio || 1, 1.6));
  const system = createSystem(compact);
  return {
    update: system.update,
    resize(w: number, h: number) { renderer.setSize(w, h, false); system.resize(w, h); },
    draw(dt: number, place: (id: string, x: number, y: number) => void) {
      system.advance(dt, place);
      renderer.render(system.world, system.camera);
    },
    destroy() { system.dispose(); renderer.dispose(); },
  };
}
