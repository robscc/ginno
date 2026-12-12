import * as T from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { buildHull, courier } from "./courier";

/** Render on camera changes even when the session clock is paused. */
export function inspectCourier(renderer: T.WebGLRenderer) {
  const world = new T.Scene();
  const camera = new T.PerspectiveCamera(31, 1, 0.02, 100);
  camera.up.set(0, 0, 1);
  camera.position.set(1.26, 1.6, 1.23);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enablePan = false;
  controls.minDistance = 1.05;
  controls.maxDistance = 5;
  controls.update();
  const group = new T.Group();
  const { ship, halo, jet, beacon } = courier(group, buildHull());
  halo.visible = false;
  const key = new T.DirectionalLight(0xffe3c7, 3.7);
  key.position.set(-3, 2, 4);
  const edge = new T.DirectionalLight(0x87caff, 4.3);
  edge.position.set(2, -3, -0.2);
  world.add(group, key, edge, new T.HemisphereLight(0xd3e4ff, 0x7a819d, 1.52));
  const sky = new T.Mesh(
    new T.PlaneGeometry(2, 2),
    new T.ShaderMaterial({
      depthWrite: false,
      depthTest: false,
      vertexShader: `varying vec2 v;void main(){v=uv;gl_Position=vec4(position.xy,1.,1.);}`,
      fragmentShader: `varying vec2 v;void main(){
      float f=exp(-4.*distance(v,vec2(.47,.54)));
      gl_FragColor=vec4(vec3(.024,.045,.089)+vec3(.09,.19,.29)*f,1.);
    }`,
    }),
  );
  sky.frustumCulled = false;
  sky.renderOrder = -1;
  world.add(sky);
  const render = () => renderer.render(world, camera);
  controls.addEventListener("change", render);
  let clock = 0;
  return {
    resize(width: number, height: number) {
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
    },
    draw(dt: number, color: number, running: boolean) {
      clock += dt;
      ship.rotation.z = clock * 0.22;
      beacon.color.set(color);
      jet.visible = running;
      jet.scale.y = 1 + 0.05 * Math.sin(clock * 9);
      render();
    },
    dispose() {
      controls.removeEventListener("change", render);
      controls.dispose();
      const materials = new Set<T.Material>();
      world.traverse((node) => {
        if (node instanceof T.Mesh) {
          node.geometry.dispose();
          materials.add(node.material);
        }
      });
      materials.forEach((material) => material.dispose());
      world.clear();
    },
  };
}
