// hls.js ships types for the full build only; the light build (no EME, no alt audio, no in-stream subtitles) has the same API.
declare module "hls.js/light" {
  import Hls from "hls.js";
  export default Hls;
  export * from "hls.js";
}
