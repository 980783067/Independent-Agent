import { createServer } from 'node:http';
import { readFile, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { chromium } from 'playwright-core';

const modules = new Set(['/three.webgpu.js', '/three.core.js', '/three.tsl.js']);
const server = createServer(async (request, response) => {
  if (request.url === '/') {
    response.setHeader('Content-Type', 'text/html');
    response.end('<!doctype html><title>PC-02 WebGPU</title>');
    return;
  }
  if (!modules.has(request.url)) {
    response.writeHead(404).end();
    return;
  }
  try {
    const script = await readFile(new URL('./node_modules/three/build' + request.url, import.meta.url));
    response.setHeader('Content-Type', 'text/javascript');
    response.end(script);
  } catch {
    response.writeHead(500).end();
  }
});

server.listen(0, '127.0.0.1');
await once(server, 'listening');
let browser;
try {
  browser = await chromium.launch({
    executablePath: process.env.CHROME_BIN,
    chromiumSandbox: true,
    headless: true,
    args: ['--no-proxy-server'],
  });
  const page = await browser.newPage();
  await page.goto('http://127.0.0.1:' + server.address().port);
  const spec = process.argv[2] === '--scene' ? JSON.parse(await readFile('scene.json','utf8')) : null;
  let frame = 0;
  if (spec) await page.exposeFunction('saveFrame', async data => {
    if (++frame > spec.frames) throw new Error('Too many frames');
    await writeFile('frame_'+String(frame).padStart(4,'0')+'.png',Buffer.from(data,'base64'),{flag:'wx'});
  });
  const result = await page.evaluate(async d => {
    const adapter = await navigator.gpu?.requestAdapter();
    if (!adapter || adapter.info.isFallbackAdapter) {
      throw new Error('Chrome did not provide a hardware WebGPU adapter');
    }
    const THREE = await import('/three.webgpu.js');
    const renderer = new THREE.WebGPURenderer();
    try {
      await renderer.init();
      if (!renderer.backend.isWebGPUBackend) {
        throw new Error('Three.js did not select the WebGPU backend');
      }
      if (d) {
        const {width:w,height:h} = d;
        renderer.setSize(w,h);
        const scene = new THREE.Scene();
        scene.background = new THREE.Color(0x697286);
        const camera = new THREE.PerspectiveCamera(2*Math.atan(0.36*Math.min(1,h/w))*180/Math.PI,w/h,0.1,1000);
        camera.up.set(0,0,1);
        camera.position.set(...d.camera);
        camera.lookAt(...d.target);
        scene.add(new THREE.AmbientLight(0xe0eaff,0.85));
        for (const xyz of [[-3,-4,6],[4,2,5]]) {
          const light = new THREE.DirectionalLight(0xffffff,1.65);
          light.position.set(...xyz);
          scene.add(light);
        }
        const shapes = {
          sphere:()=>new THREE.SphereGeometry(1,32,24), cube:()=>new THREE.BoxGeometry(2,2,2),
          plane:()=>new THREE.PlaneGeometry(2,2), torus:()=>new THREE.TorusGeometry(1,.25,16,48),
          cylinder:()=>new THREE.CylinderGeometry(1,1,2,48).rotateX(Math.PI/2),
          cone:()=>new THREE.ConeGeometry(1,2,48).rotateX(Math.PI/2)
        };
        const meshes = d.objects.map(o=>{
          const mesh = new THREE.Mesh(shapes[o.shape](),new THREE.MeshStandardMaterial({
            color:o.color || '#25B6CD',side:THREE.DoubleSide
          }));
          mesh.scale.set(...(o.scale || [1,1,1]));
          scene.add(mesh);
          return mesh;
        });
        const start = performance.now();
        for (let i=0;i<d.frames;i++) {
          const t=i/Math.max(1,d.frames-1);
          meshes.forEach((mesh,j)=>{
            const o=d.objects[j], a=o.location||[0,0,0];
            mesh.position.set(...a.map((v,k)=>v+t*((o.end||a)[k]-v)));
            mesh.rotation.set(...[0,1,2].map(k=>((o.rotation?.[k]||0)+t*(o.spin?.[k]||0))*Math.PI/180),'ZYX');
          });
          renderer.render(scene,camera);
          await window.saveFrame(renderer.domElement.toDataURL('image/png').split(',')[1]);
        }
        return {frames:d.frames,ms:performance.now()-start,vendor:adapter.info.vendor};
      }
      const target = new THREE.RenderTarget(16, 16);
      const scene = new THREE.Scene();
      const camera = new THREE.PerspectiveCamera(60, 1, 0.1, 10);
      camera.position.z = 3;
      const mesh = new THREE.Mesh(new THREE.BoxGeometry(), new THREE.MeshBasicMaterial({color: 0xff0000}));
      scene.add(mesh);
      renderer.setRenderTarget(target);
      renderer.render(scene, camera);
      const pixel = Array.from(await renderer.readRenderTargetPixelsAsync(target, 8, 8, 1, 1)).slice(0, 4);
      target.dispose();
      mesh.geometry.dispose();
      mesh.material.dispose();
      if (pixel[0] < 200 || pixel[1] > 25 || pixel[2] > 25) {
        throw new Error('Unexpected Three.js WebGPU pixel ' + JSON.stringify(pixel));
      }
      return {
        three_revision: THREE.REVISION, vendor: adapter.info.vendor, architecture: adapter.info.architecture,
        fallback: adapter.info.isFallbackAdapter, pixel,
      };
    } finally {
      renderer.dispose();
    }
  },spec);
  console.log(JSON.stringify({chrome: browser.version(), ...result}));
} finally {
  try {
    await browser?.close();
  } finally {
    server.close();
  }
}
