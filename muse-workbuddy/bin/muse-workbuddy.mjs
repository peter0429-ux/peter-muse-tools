#!/usr/bin/env node
import { runCli } from "../src/cli.mjs";

runCli()
  .then((code) => {
    if (Number.isInteger(code) && code !== 0) process.exitCode = code;
  })
  .catch((error) => {
    console.error(`错误：${error instanceof Error ? error.message : String(error)}`);
    process.exitCode = 1;
  });
