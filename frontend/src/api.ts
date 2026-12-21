import { useEffect, useState } from "react";
import type { Execution, Opportunity, Snapshot } from "./types";

export type Link = "connecting" | "live" | "reconnecting" | "no-database";

async function getJson<T>(path: string): Promise<T> {
  const r = await fetch(path, { headers: { accept: "application/json" } });
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return (await r.json()) as T;
}

/** One REST load, then a WebSocket that pushes a fresh snapshot whenever the bot's database changes. */
async function loadOverRest(): Promise<Snapshot> {
  const [status, opps, execs, pnl, config] = await Promise.all([
    getJson<Omit<Snapshot, "opportunities" | "executions" | "pnl" | "config">>("/api/status"),
    getJson<{ items: Opportunity[] }>("/api/opportunities?limit=100"),
    getJson<{ items: Execution[] }>("/api/executions?limit=100"),
    getJson<Snapshot["pnl"]>("/api/pnl"),
    getJson<{ config: Snapshot["config"] }>("/api/config"),
  ]);
  return { ...status, opportunities: opps.items, executions: execs.items, pnl, config: config.config };
}

export function useDashboard(): { data: Snapshot | null; link: Link; error: string | null } {
  const [data, setData] = useState<Snapshot | null>(null);
  const [link, setLink] = useState<Link>("connecting");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let closed = false;
    let socket: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;

    loadOverRest()
      .then((s) => {
        if (!closed) setData((cur) => cur ?? s);
      })
      .catch((e: unknown) => {
        if (!closed) setError(String(e));
      });

    const connect = () => {
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${window.location.host}/ws`);
      socket = ws;
      ws.addEventListener("open", () => {
        attempt = 0;
        setLink("live");
      });
      ws.addEventListener("message", (ev: MessageEvent<string>) => {
        const msg = JSON.parse(ev.data) as { type: string } & Partial<Snapshot>;
        if (msg.type === "snapshot") {
          setData(msg as Snapshot);
          setError(null);
          setLink("live");
        } else if (msg.type === "waiting") {
          setLink("no-database");
        }
      });
      ws.addEventListener("close", () => {
        if (closed) return;
        setLink("reconnecting");
        attempt += 1;
        retry = setTimeout(connect, Math.min(1000 * 2 ** attempt, 15_000));
      });
    };
    connect();

    return () => {
      closed = true;
      if (retry) clearTimeout(retry);
      socket?.close();
    };
  }, []);

  return { data, link, error };
}
