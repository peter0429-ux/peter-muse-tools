/**
 * QR rendering for the login flow. The encoder itself is the vendored
 * qrcode-generator library (MIT); PNG encoding and terminal rendering are done
 * here with Node built-ins.
 */
import zlib from "node:zlib";
import qrcode from "../../vendor/qrcode.mjs";

const CRC_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let index = 0; index < 256; index += 1) {
    let value = index;
    for (let bit = 0; bit < 8; bit += 1) {
      value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
    }
    table[index] = value >>> 0;
  }
  return table;
})();

function crc32(buffer) {
  let crc = 0xffffffff;
  for (const byte of buffer) {
    crc = CRC_TABLE[(crc ^ byte) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function pngChunk(type, data) {
  const length = Buffer.alloc(4);
  length.writeUInt32BE(data.length, 0);
  const typeBuffer = Buffer.from(type, "ascii");
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(Buffer.concat([typeBuffer, data])), 0);
  return Buffer.concat([length, typeBuffer, data, crc]);
}

export function qrMatrix(text, errorCorrectionLevel = "M") {
  const code = qrcode(0, errorCorrectionLevel);
  code.addData(text, "Byte");
  code.make();
  const count = code.getModuleCount();
  return Array.from({ length: count }, (_, row) =>
    Array.from({ length: count }, (_, column) => code.isDark(row, column)),
  );
}

function paddedMatrix(text, margin) {
  const matrix = qrMatrix(text);
  const count = matrix.length;
  const size = count + margin * 2;
  const padded = Array.from({ length: size }, () => Array(size).fill(false));
  for (let row = 0; row < count; row += 1) {
    for (let column = 0; column < count; column += 1) {
      padded[row + margin][column + margin] = matrix[row][column];
    }
  }
  return padded;
}

/** Convert a QR matrix to a grayscale PNG buffer. */
export function qrToPng(text, { scale = 8, margin = 4 } = {}) {
  const matrix = paddedMatrix(text, margin);
  const modules = matrix.length;
  const size = modules * scale;

  const raw = Buffer.alloc((size + 1) * size);
  let offset = 0;
  for (let y = 0; y < size; y += 1) {
    raw[offset] = 0; // filter type: None
    offset += 1;
    const row = matrix[Math.floor(y / scale)];
    for (let x = 0; x < size; x += 1) {
      raw[offset] = row[Math.floor(x / scale)] ? 0 : 255;
      offset += 1;
    }
  }

  const header = Buffer.alloc(13);
  header.writeUInt32BE(size, 0);
  header.writeUInt32BE(size, 4);
  header[8] = 8; // bit depth
  header[9] = 0; // grayscale
  header[10] = 0;
  header[11] = 0;
  header[12] = 0;

  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk("IHDR", header),
    pngChunk("IDAT", zlib.deflateSync(raw, { level: 9 })),
    pngChunk("IEND", Buffer.alloc(0)),
  ]);
}

/**
 * Unicode QR for a dark-background chat/terminal. Light modules are drawn as
 * foreground blocks; dark modules are left transparent.
 */
export function qrToText(text, { margin = 4 } = {}) {
  const matrix = paddedMatrix(text, margin);
  if (matrix.length % 2 !== 0) matrix.push(Array(matrix.length).fill(false));
  const lines = [];
  for (let row = 0; row < matrix.length; row += 2) {
    let line = "";
    for (let column = 0; column < matrix.length; column += 1) {
      const topLight = !matrix[row][column];
      const bottomLight = !matrix[row + 1][column];
      if (topLight && bottomLight) line += "█";
      else if (topLight) line += "▀";
      else if (bottomLight) line += "▄";
      else line += " ";
    }
    lines.push(line);
  }
  return lines.join("\n");
}

/**
 * ANSI-colored QR that forces dark modules on a white background, independent
 * of the terminal theme. Use this for `muse-netease login` output.
 */
export function qrToAnsi(text, { margin = 4 } = {}) {
  const matrix = paddedMatrix(text, margin);
  if (matrix.length % 2 !== 0) matrix.push(Array(matrix.length).fill(false));
  const lines = [];
  for (let row = 0; row < matrix.length; row += 2) {
    let line = "\x1b[30;107m";
    for (let column = 0; column < matrix.length; column += 1) {
      const topDark = matrix[row][column];
      const bottomDark = matrix[row + 1][column];
      if (topDark && bottomDark) line += "█";
      else if (topDark) line += "▀";
      else if (bottomDark) line += "▄";
      else line += " ";
    }
    line += "\x1b[0m";
    lines.push(line);
  }
  return lines.join("\n");
}
