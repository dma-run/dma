import http from "node:http";
import https from "node:https";

export const userAgent = "dma";

export function httpUrl(value: string) {
  const url = new URL(value);
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || url.hash || url.hostname.startsWith("[")) {
    throw new Error("Invalid URL.");
  }
  return url;
}

export function readHttp(url: URL, timeout: number, maxBytes: number, body?: string) {
  return new Promise<{ status: number; text: string }>((resolve, reject) => {
    const transport = url.protocol === "https:" ? https : http;
    const headers: http.OutgoingHttpHeaders = { "User-Agent": userAgent, Accept: "application/json" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      headers["Content-Length"] = Buffer.byteLength(body);
    }
    const request = transport.request(url, {
      method: body === undefined ? "GET" : "POST", family: 4, headers,
    }, response => {
      const chunks: Buffer[] = [];
      let size = 0;
      response.on("error", reject);
      response.on("data", (chunk: Buffer) => {
        size += chunk.length;
        if (size > maxBytes) request.destroy(new Error("Response too large."));
        else chunks.push(chunk);
      });
      response.on("end", () => resolve({
        status: response.statusCode ?? 0, text: Buffer.concat(chunks).toString("utf8"),
      }));
    });
    const timer = setTimeout(() => request.destroy(new Error("Request timed out.")), timeout);
    request.on("close", () => clearTimeout(timer));
    request.on("error", reject);
    request.end(body);
  });
}
