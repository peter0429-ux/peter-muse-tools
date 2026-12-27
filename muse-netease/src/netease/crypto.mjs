/**
 * Request encryption used by the NetEase Cloud Music web player (weapi) and
 * desktop/mobile API endpoints (eapi).
 *
 * Only Node built-ins are used. The algorithms and constants are the same ones
 * used by NeteaseCloudMusicApi and other community clients.
 */
import { createCipheriv, createDecipheriv, createHash, randomInt } from "node:crypto";

const IV = "0102030405060708";
const PRESET_KEY = "0CoJUm6Qyw8W8jud";
const EAPI_KEY = "e82ckenh8dichen8";
const BASE62 = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";

// NetEase web player RSA public key (1024-bit, exponent 65537).
const RSA_MODULUS = BigInt(
  "0x00e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b725152b3ab17a876aea8a5aa76d2e417629ec4ee341f56135fccf695280104e0312ecbda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424d813cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7",
);
const RSA_EXPONENT = 65537n;

function aesCbcBase64(text, key) {
  const cipher = createCipheriv("aes-128-cbc", Buffer.from(key, "utf8"), Buffer.from(IV, "utf8"));
  return Buffer.concat([cipher.update(text, "utf8"), cipher.final()]).toString("base64");
}

function aesEcbHexUpper(text, key) {
  const cipher = createCipheriv("aes-128-ecb", Buffer.from(key, "utf8"), null);
  return Buffer.concat([cipher.update(text, "utf8"), cipher.final()]).toString("hex").toUpperCase();
}

function modPow(base, exponent, modulus) {
  let result = 1n;
  base %= modulus;
  while (exponent > 0n) {
    if (exponent & 1n) result = (result * base) % modulus;
    base = (base * base) % modulus;
    exponent >>= 1n;
  }
  return result;
}

/** Textbook RSA without padding, matching NetEase's implementation. */
function rsaNoPadding(text) {
  const message = BigInt("0x" + Buffer.from(text, "utf8").toString("hex"));
  return modPow(message, RSA_EXPONENT, RSA_MODULUS).toString(16).padStart(256, "0");
}

export function randomSecretKey() {
  let key = "";
  for (let index = 0; index < 16; index += 1) key += BASE62.charAt(randomInt(62));
  return key;
}

export function weapi(data, secretKey = randomSecretKey()) {
  const text = JSON.stringify(data);
  return {
    params: aesCbcBase64(aesCbcBase64(text, PRESET_KEY), secretKey),
    encSecKey: rsaNoPadding(secretKey.split("").reverse().join("")),
  };
}

export function eapi(uri, data) {
  const text = typeof data === "string" ? data : JSON.stringify(data);
  const digest = createHash("md5").update(`nobody${uri}use${text}md5forencrypt`).digest("hex");
  return {
    params: aesEcbHexUpper(`${uri}-36cd479b6b5-${text}-36cd479b6b5-${digest}`, EAPI_KEY),
  };
}

// Decryption helpers are exported for tests and debugging. They are not used
// by the MCP server at runtime.

export function weapiDecrypt(params, secretKey) {
  const decrypt = (base64, key) => {
    const decipher = createDecipheriv("aes-128-cbc", Buffer.from(key, "utf8"), Buffer.from(IV, "utf8"));
    return Buffer.concat([decipher.update(Buffer.from(base64, "base64")), decipher.final()]).toString("utf8");
  };
  return JSON.parse(decrypt(decrypt(params, secretKey), PRESET_KEY));
}

export function eapiDecrypt(params) {
  const decipher = createDecipheriv("aes-128-ecb", Buffer.from(EAPI_KEY, "utf8"), null);
  const plain = Buffer.concat([decipher.update(Buffer.from(params, "hex")), decipher.final()]).toString("utf8");
  const match = plain.match(/^(.*?)-36cd479b6b5-(.*)-36cd479b6b5-([0-9a-f]{32})$/s);
  if (!match) throw new Error("eapi payload format is invalid");
  return { uri: match[1], data: JSON.parse(match[2]) };
}
