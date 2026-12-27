import { readFileSync } from "node:fs";
import path from "node:path";
import { expandUserPath, bridgePaths } from "./config.mjs";
import { ensureDir, pathExists, readJsonFile, writeJsonAtomic } from "./util/fs.mjs";

const SECRET_REF_PATTERN = /\$\{(apiKey|secret:([A-Za-z_][A-Za-z0-9_]*)|env:([A-Za-z_][A-Za-z0-9_]*))\}/g;

export class SecretError extends Error {
  constructor(message) {
    super(message);
    this.name = "SecretError";
    this.code = "SECRET_ERROR";
  }
}

export async function readSecrets(home) {
  const file = bridgePaths(home).secrets;
  if (!(await pathExists(file))) return {};
  const parsed = await readJsonFile(file);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new SecretError(`${file} must contain a JSON object.`);
  }
  for (const [name, value] of Object.entries(parsed)) {
    if (!/^[A-Za-z0-9_.-]+$/.test(name)) {
      throw new SecretError(`Invalid secret name "${name}" in ${file}.`);
    }
    if (typeof value !== "string") {
      throw new SecretError(`Secret "${name}" must be a string.`);
    }
  }
  return parsed;
}

export async function writeSecrets(home, secrets) {
  const paths = bridgePaths(home);
  await ensureDir(paths.home, 0o700);
  await writeJsonAtomic(paths.secrets, secrets, 0o600);
}

function readSecretFile(file, baseDir) {
  const resolved = path.isAbsolute(file) ? file : path.resolve(baseDir, file);
  try {
    return readFileSync(resolved, "utf8").replace(/\r?\n$/, "");
  } catch (error) {
    throw new SecretError(`Could not read secret file ${resolved}: ${error.code ?? error.message}`);
  }
}

export function resolveRef(ref, { env = process.env, secrets = {}, baseDir = process.cwd() } = {}) {
  if (ref === undefined) return undefined;
  if (typeof ref === "string") {
    if (ref.length === 0) throw new SecretError("Secret reference is empty.");
    return ref;
  }
  if (ref && typeof ref === "object") {
    if (Object.prototype.hasOwnProperty.call(ref, "env")) {
      const value = env[ref.env];
      if (typeof value !== "string" || value.length === 0) {
        throw new SecretError(`Environment variable ${ref.env} is not set.`);
      }
      return value;
    }
    if (Object.prototype.hasOwnProperty.call(ref, "secret")) {
      const value = secrets[ref.secret];
      if (typeof value !== "string" || value.length === 0) {
        throw new SecretError(
          `Secret "${ref.secret}" is not set. Run: muse-agents secrets set ${ref.secret}`,
        );
      }
      return value;
    }
    if (Object.prototype.hasOwnProperty.call(ref, "file")) {
      const value = readSecretFile(ref.file, baseDir);
      if (!value) throw new SecretError(`Secret file ${ref.file} is empty.`);
      return value;
    }
  }
  throw new SecretError("Invalid secret reference. Use a string, {env}, {secret} or {file}.");
}

export class SecretResolver {
  constructor({ env = process.env, secrets = {}, baseDir = process.cwd(), osHome } = {}) {
    this.env = env;
    this.secrets = secrets;
    this.baseDir = baseDir;
    this.osHome = osHome;
  }

  resolveRef(ref) {
    let value = ref;
    if (ref && typeof ref === "object" && Object.prototype.hasOwnProperty.call(ref, "file")) {
      const expanded = expandUserPath(ref.file, this.osHome);
      value = { file: path.isAbsolute(expanded) ? expanded : path.resolve(this.baseDir, expanded) };
    }
    return resolveRef(value, {
      env: this.env,
      secrets: this.secrets,
      baseDir: this.baseDir,
    });
  }

  /**
   * Interpolate only the explicit placeholder forms supported by the bridge:
   * ${apiKey}, ${env:NAME}, and ${secret:NAME}. Unknown ${...} text is left
   * untouched so ordinary shell-looking environment values are not mangled.
   */
  resolveTemplate(template, { apiKey, label = "value" } = {}) {
    if (typeof template !== "string") return template;
    return template.replace(SECRET_REF_PATTERN, (match, kind, secretName, envName) => {
      if (kind === "apiKey") {
        if (apiKey === undefined) {
          throw new SecretError(`${label} references \${apiKey}, but no API key is configured.`);
        }
        return apiKey;
      }
      if (kind.startsWith("secret:")) {
        const value = this.secrets[secretName];
        if (typeof value !== "string" || value.length === 0) {
          throw new SecretError(`Secret "${secretName}" is not set. Run: muse-agents secrets set ${secretName}`);
        }
        return value;
      }
      if (kind.startsWith("env:")) {
        const value = this.env[envName];
        return typeof value === "string" ? value : "";
      }
      return match;
    });
  }

  resolveServerToken(ref) {
    let token;
    if (this.env.MUSE_AGENTS_TOKEN) {
      token = this.env.MUSE_AGENTS_TOKEN;
    } else if (ref !== undefined) {
      token = this.resolveRef(ref);
    }
    if (typeof token === "string") token = token.trim();
    return token || undefined;
  }
}

export function makeRedactor(values) {
  const clean = [
    ...new Set(
      values.filter((value) => typeof value === "string" && value.length >= 6),
    ),
  ].sort((a, b) => b.length - a.length);
  if (clean.length === 0) return (text) => text;
  return (input) => {
    let text = typeof input === "string" ? input : String(input ?? "");
    for (const value of clean) {
      if (text.includes(value)) text = text.split(value).join("[REDACTED]");
    }
    return text;
  };
}

export function redactKnownSecrets(text, { secrets = {}, extra = [] } = {}) {
  const redact = makeRedactor([...Object.values(secrets), ...extra]);
  return redact(text);
}

