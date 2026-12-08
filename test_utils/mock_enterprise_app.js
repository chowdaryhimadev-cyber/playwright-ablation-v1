/**
 * test_utils/mock_enterprise_app.js
 * ==================================
 * Standalone Node.js HTTP server providing a deterministic testbed for
 * verifying Anti-Fake-Pass Sentinel and Autonomous QA pipelines.
 * 
 * Routes:
 * 1. GET / - Healthy E-commerce checkout interface with proper mathematical values.
 * 2. GET /math-bug - Interface with intentional ledger mismatch (math invariant bug).
 * 3. GET /silent-crash - Visually looks normal, but clicking button triggers unhandled TypeError in background.
 * 4. GET /api-fail - Visually looks normal, but clicking button fires fetch() to /api/checkout returning 500.
 * 5. POST /api/checkout - Endpoint returning 500 Internal Server Error for testing telemetry sentinel.
 */

import http from 'http';

const PORT = 4321;

const server = http.createServer((req, res) => {
  const url = req.url;

  if (url === '/api/checkout') {
    res.writeHead(500, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ error: 'Database transaction lock timeout: 500 Internal Server Error' }));
    return;
  }

  if (url === '/silent-crash') {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    res.end(`
      <!DOCTYPE html>
      <html>
      <head><title>Silent Crash Target</title></head>
      <body>
        <main>
          <h1>Enterprise Checkout</h1>
          <button id="complete-order-btn" onclick="triggerFatalCrash()">Complete Order</button>
          <div id="order-status">Pending</div>
        </main>
        <script>
          function triggerFatalCrash() {
            document.getElementById('order-status').innerText = 'Order Completed!';
            // Immediate throw in microtask so window.onerror catches it reliably
            Promise.resolve().then(() => {
              throw new TypeError("Cannot read properties of undefined (reading 'triggerFatalTypeError')");
            });
          }
        </script>
      </body>
      </html>
    `);
    return;
  }

  if (url === '/api-fail') {
    res.writeHead(200, { 'Content-Type': 'text/html' });
    res.end(`
      <!DOCTYPE html>
      <html>
      <head><title>500 API Fail Target</title></head>
      <body>
        <main>
          <h1>Enterprise Payment</h1>
          <button id="pay-btn" onclick="submitPayment()">Submit Payment</button>
          <div id="payment-status">Ready</div>
        </main>
        <script>
          async function submitPayment() {
            document.getElementById('payment-status').innerText = 'Payment Sent!';
            // Explicit relative fetch triggering 500
            try {
              await fetch('/api/checkout', { method: 'POST' });
            } catch (err) {
              console.error('Fetch failed:', err);
            }
          }
        </script>
      </body>
      </html>
    `);
    return;
  }

  // Default: Healthy E-commerce checkout interface
  res.writeHead(200, { 'Content-Type': 'text/html' });
  res.end(`
    <!DOCTYPE html>
    <html>
    <head><title>Enterprise Store</title></head>
    <body>
      <main>
        <h1>Shopping Cart</h1>
        <div id="items">
          <div class="cart-item">Widget A - $50.00</div>
          <div class="cart-item">Widget B - $50.00</div>
        </div>
        <div id="subtotal">Subtotal: $100.00</div>
        <div id="tax">Tax: $10.00</div>
        <div id="shipping">Shipping: $5.00</div>
        <div id="total">Total: $115.00</div>
        <button id="checkout-btn" onclick="document.getElementById('total').innerText='Order Confirmed'">Checkout</button>
      </main>
    </body>
    </html>
  `);
});

server.listen(PORT, '127.0.0.1', () => {
  console.log(`Mock enterprise app listening at http://127.0.0.1:${PORT}`);
});
