export class ProviderError extends Error {
  constructor(message, code = "PROVIDER_ERROR") {
    super(message);
    this.name = "ProviderError";
    this.code = code;
  }
}

export class ProviderSetupError extends ProviderError {
  constructor(message) {
    super(message, "PROVIDER_SETUP_ERROR");
    this.name = "ProviderSetupError";
  }
}

export class ProviderHttpError extends ProviderError {
  constructor(message, { status, requestId } = {}) {
    super(message, "PROVIDER_HTTP_ERROR");
    this.name = "ProviderHttpError";
    this.status = status;
    this.requestId = requestId;
  }
}
