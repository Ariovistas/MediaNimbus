import Hls from "hls.js/light";
import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import { api } from "../api";
import { formatTime } from "../lib";
import { ErrorNote } from "../ui";

export interface PlayerHandle {
  seek: (t: number) => void;
}

interface Level {
  index: number;
  label: string;
}

/** Private HLS player: asks for a short-lived playback grant, then plays the signed manifest with hls.js. */
export const Player = forwardRef<PlayerHandle, { jobId: string; hasCaptions: boolean; onTime?: (t: number) => void }>(
  function Player({ jobId, hasCaptions, onTime }, ref) {
    const video = useRef<HTMLVideoElement>(null);
    const hls = useRef<Hls | undefined>(undefined);
    const [levels, setLevels] = useState<Level[]>([]);
    const [level, setLevel] = useState(-1);
    const [playing, setPlaying] = useState<string>("");
    const [grant, setGrant] = useState<{ captions_url: string; poster_url: string; expires_at: number }>();
    const [error, setError] = useState<Error>();

    useImperativeHandle(ref, () => ({
      seek: (t: number) => {
        if (video.current) {
          video.current.currentTime = t;
          void video.current.play().catch(() => undefined);
        }
      },
    }));

    useEffect(() => {
      let disposed = false;
      (async () => {
        try {
          const g = await api.playback(jobId);
          if (disposed || !video.current) return;
          setGrant(g);
          const v = video.current;
          if (Hls.isSupported()) {
            const h = new Hls({ enableWorker: true });
            hls.current = h;
            h.on(Hls.Events.MANIFEST_PARSED, (_e, data) => {
              setLevels(data.levels.map((l, index) => ({ index, label: `${l.height}p · ${Math.round(l.bitrate / 1000)} kbps` })));
            });
            h.on(Hls.Events.LEVEL_SWITCHED, (_e, data) => {
              const l = h.levels[data.level];
              if (l) setPlaying(`${l.height}p`);
            });
            h.on(Hls.Events.ERROR, (_e, data) => {
              if (!data.fatal) return;
              const codec = /codec/i.test(String(data.details));
              setError(
                new Error(
                  codec
                    ? "This browser cannot decode H.264/AAC video. Chrome, Edge, Firefox and Safari can."
                    : `Playback stopped (${data.details}). If the page was open a long time the grant expired; reload for a new one.`,
                ),
              );
            });
            h.loadSource(g.manifest_url);
            h.attachMedia(v);
          } else if (v.canPlayType("application/vnd.apple.mpegurl")) {
            v.src = g.manifest_url;
          } else {
            setError(new Error("This browser cannot play HLS."));
          }
        } catch (e) {
          setError(e as Error);
        }
      })();
      return () => {
        disposed = true;
        hls.current?.destroy();
        hls.current = undefined;
      };
    }, [jobId]);

    const pick = (i: number) => {
      setLevel(i);
      if (hls.current) hls.current.currentLevel = i;
    };

    return (
      <div className="player">
        <video
          ref={video}
          controls
          playsInline
          crossOrigin="anonymous"
          poster={grant?.poster_url}
          onTimeUpdate={(e) => onTime?.((e.target as HTMLVideoElement).currentTime)}
          aria-label="Video player"
        >
          {grant && hasCaptions && <track kind="captions" src={grant.captions_url} srcLang="en" label="English" default />}
        </video>
        <div className="player-bar">
          <label className="inline">
            Quality
            <select value={level} onChange={(e) => pick(Number(e.target.value))} disabled={!levels.length}>
              <option value={-1}>Auto{playing ? ` (${playing})` : ""}</option>
              {levels.map((l) => (
                <option key={l.index} value={l.index}>
                  {l.label}
                </option>
              ))}
            </select>
          </label>
          {grant && (
            <span className="muted small">
              Signed grant, valid until {new Date(grant.expires_at * 1000).toLocaleTimeString()}
            </span>
          )}
        </div>
        <ErrorNote error={error} />
      </div>
    );
  },
);

export { formatTime };
