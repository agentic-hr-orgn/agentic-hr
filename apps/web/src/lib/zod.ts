import { z } from "zod";

// Disable Zod v4's runtime `Function("")` JIT compiler probe so strict CSP
// (`script-src 'self'` without `'unsafe-eval'`) emits zero violations.
z.config({ jitless: true });

export { z };
