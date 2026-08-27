#!/usr/bin/env node

import { createHash, createDecipheriv } from "node:crypto";
import { mkdir, open, stat } from "node:fs/promises";
import { createWriteStream } from "node:fs";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import path from "node:path";

const sourceUrl = process.argv[2];
const outputPath = process.argv[3] || "";

if (!sourceUrl) {
  console.error(JSON.stringify({
    ok: false,
    code: "USAGE",
    message: "Usage: node resolve_italent_video.mjs <source-url> [output-file]",
  }));
  process.exit(2);
}

const cookies = new Map();
const userAgent =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

function publicUrl(rawUrl) {
  try {
    const url = new URL(rawUrl);
    return `${url.origin}${url.pathname}`;
  } catch {
    return "";
  }
}

function saveCookies(response) {
  let setCookies = [];
  if (typeof response.headers.getSetCookie === "function") {
    setCookies = response.headers.getSetCookie();
  } else {
    const header = response.headers.get("set-cookie");
    if (header) setCookies = header.split(/,(?=\s*[^;,=\s]+=)/);
  }

  for (const setCookie of setCookies) {
    const pair = setCookie.split(";", 1)[0];
    const separator = pair.indexOf("=");
    if (separator > 0) {
      cookies.set(pair.slice(0, separator), pair.slice(separator + 1));
    }
  }
}

function cookieHeader() {
  return [...cookies].map(([name, value]) => `${name}=${value}`).join("; ");
}

async function request(rawUrl, headers = {}, sendCookies = true) {
  const requestHeaders = new Headers({
    "user-agent": userAgent,
    ...headers,
  });
  if (sendCookies && cookies.size) requestHeaders.set("cookie", cookieHeader());

  const response = await fetch(rawUrl, {
    redirect: "manual",
    headers: requestHeaders,
  });
  saveCookies(response);
  return response;
}

function locationOf(response, baseUrl) {
  const location = response.headers.get("location");
  return location ? new URL(location, baseUrl).toString() : "";
}

function fail(code, message) {
  console.error(JSON.stringify({ ok: false, code, message }));
  process.exit(1);
}

function digest(algorithm, value) {
  return createHash(algorithm).update(value).digest("hex").toLowerCase();
}

// This reproduces the ordering used by the page's request-signing code.
function signingSearch(searchParams) {
  const params = new URLSearchParams(searchParams.toString());
  params.delete("quark_s");
  params.delete("_qrt");
  params.sort();

  const values = new Map();
  for (const pair of params.toString().split("&")) {
    if (!pair) continue;
    const separator = pair.indexOf("=");
    const key = separator < 0 ? pair : pair.slice(0, separator);
    const value = separator < 0 ? "" : pair.slice(separator + 1);
    if (!values.has(key)) values.set(key, value);
  }

  return [...values.keys()]
    .sort()
    .map((key) => `${key}=${values.get(key)}`)
    .join("&")
    .replaceAll('"', "%22")
    .replaceAll("'", "%27") || "-";
}

function decryptTablePatch(encrypted, publicKey) {
  const key = Buffer.from(publicKey.slice(0, 44), "base64");
  const iv = Buffer.from(publicKey.slice(44), "base64");
  if (![16, 24, 32].includes(key.length) || iv.length !== 16) {
    throw new Error("invalid signing key material");
  }

  const decipher = createDecipheriv(`aes-${key.length * 8}-cbc`, key, iv);
  const plaintext = Buffer.concat([
    decipher.update(Buffer.from(encrypted, "base64")),
    decipher.final(),
  ]).toString("utf8");
  return JSON.parse(plaintext);
}

async function downloadVideo(videoUrl) {
  const response = await request(
    videoUrl,
    {
      accept: "video/*,application/octet-stream;q=0.9,*/*;q=0.8",
      referer: "https://cloud.italent.cn/",
    },
    false,
  );
  const contentType = response.headers.get("content-type") || "";
  if (![200, 206].includes(response.status)) {
    throw new Error(`video response status ${response.status}`);
  }
  if (!contentType.toLowerCase().startsWith("video/") &&
      !/\.mp4(?:$|\?)/i.test(videoUrl)) {
    throw new Error(`video response is not media (${contentType || "unknown"})`);
  }
  if (!response.body) throw new Error("video response has no body");

  await mkdir(path.dirname(outputPath), { recursive: true });
  await pipeline(Readable.fromWeb(response.body), createWriteStream(outputPath));
  const fileInfo = await stat(outputPath);
  if (fileInfo.size < 1024) throw new Error("downloaded video is unexpectedly small");
  return { contentType, sizeBytes: fileInfo.size };
}

try {
  const first = await request(sourceUrl);
  const redirectV2Url = locationOf(first, sourceUrl);
  if (!redirectV2Url) fail("NO_REDIRECT", "short link did not return a redirect");

  const redirectV2 = await request(redirectV2Url);
  // Node's fetch may expose only one of the two cookies that the browser keeps.
  // The service uses the same value for both names.
  if (cookies.has("Elink")) cookies.set("ssn_Elink", cookies.get("Elink"));

  const pageUrl = locationOf(redirectV2, redirectV2Url);
  if (!pageUrl) fail("NO_TARGET", "redirect service did not return a target page");
  if (/\/login(?:[/?#]|$)|\/portal\/error(?:[/?#]|$)/i.test(pageUrl)) {
    fail("ACCESS_CONTROL", "redirect ended at a login or access-error page");
  }

  const pageResponse = await request(
    pageUrl,
    { "upgrade-insecure-requests": "1" },
  );
  if (pageResponse.status !== 200) {
    fail("PAGE_ACCESS", `target page returned status ${pageResponse.status}`);
  }
  const pageHtml = await pageResponse.text();
  const signMatch = pageHtml.match(/BSGlobal\.sign_param\s*=\s*'([\s\S]*?)';/);
  const userMatch = pageHtml.match(/BSGlobal\.loginUserInfo\s*=\s*(\{[\s\S]*?\});/);
  if (!signMatch || !userMatch) {
    fail("PAGE_FORMAT", "target page did not contain iTalent transfer metadata");
  }

  const signData = JSON.parse(signMatch[1]);
  const userData = JSON.parse(userMatch[1]);
  const tenantId = String(userData.TenantID);
  const userId = String(userData.UserID || userData.Id);
  if (!signData.p || !signData.vt || !tenantId || !userId) {
    fail("SIGNING_METADATA", "incomplete iTalent signing metadata");
  }

  const page = new URL(pageUrl);
  const targetApp = page.searchParams.get("product") || "Recruitment";
  const tablePatchUrl = new URL("https://cloud.italent.cn/quark/s/tp");
  tablePatchUrl.searchParams.set("v", String(signData.vt));
  tablePatchUrl.searchParams.set("tid", tenantId);
  tablePatchUrl.searchParams.set("uid", userId);
  tablePatchUrl.searchParams.set("_t", String(Date.now()));
  const tablePatchResponse = await request(tablePatchUrl.toString(), {
    referer: pageUrl,
  });
  if (tablePatchResponse.status !== 200) {
    fail("SIGNING_SERVICE", `signing service returned status ${tablePatchResponse.status}`);
  }
  const tablePatchPayload = await tablePatchResponse.json();
  const tablePatch = decryptTablePatch(tablePatchPayload?.data?.tp, signData.p);

  const apiUrl = new URL(
    "https://cloud.italent.cn/mrest/AIInterview/AIInterviewMR/100000/AIInterviewInvite/GetVideoTransferPageInfo",
  );
  for (const key of ["inviteId", "answerId", "type", "shadow_context"]) {
    const value = page.searchParams.get(key);
    if (value !== null) apiUrl.searchParams.set(key, value);
  }
  apiUrl.searchParams.set("__t", String(Date.now()));
  apiUrl.searchParams.set("_qsrcapp", targetApp);

  const positions = tablePatch.p;
  const table = tablePatch.t.slice();
  const rule = [0, 1, 2, 4, 7];
  const values = [
    digest("md5", tenantId),
    digest("md5", userId),
    digest("sha1", apiUrl.pathname),
    digest("sha1", signingSearch(apiUrl.searchParams)),
    digest("md5", "-"),
  ];
  for (let index = 0; index < rule.length; index += 1) {
    table[positions[rule[index]]] = values[index];
  }
  apiUrl.searchParams.set("quark_s", digest("sha256", table.join("")));

  const apiResponse = await request(apiUrl.toString(), {
    accept: "application/json, application/xml, text/play, text/html, */*",
    referer: pageUrl,
  });
  const apiPayload = await apiResponse.json();
  const videoUrl = apiPayload?.Data?.VideoUrl;
  if (apiResponse.status !== 200 || apiPayload?.Code !== 200 || !videoUrl) {
    fail("VIDEO_API", "iTalent did not return a usable video address");
  }
  if (apiPayload?.Data?.IsExpire) fail("EXPIRED", "video link is expired");

  const result = {
    ok: true,
    sourceUrl,
    mediaUrl: publicUrl(videoUrl),
    mediaQueryKeys: [...new URL(videoUrl).searchParams.keys()],
  };
  if (outputPath) {
    Object.assign(result, await downloadVideo(videoUrl));
    result.outputPath = outputPath;
  }
  console.log(JSON.stringify(result));
} catch (error) {
  const message = error instanceof Error ? error.message : "unknown resolver error";
  fail("RESOLVER_ERROR", message);
}
