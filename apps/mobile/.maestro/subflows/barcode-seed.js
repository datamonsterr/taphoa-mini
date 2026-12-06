// Host-side setup for barcode.yaml. Real Clerk + backend, no manual barcode text field in app.
// MAESTRO_CLERK_SECRET_KEY comes from the shell, never a YAML interpolation or log.
// CLI cwd is apps/mobile (scripts/e2e-android.sh); the emulator uses 10.0.2.2,
// while this HTTP client and the fixture upload use the host's localhost/filesystem.
var base =
  typeof MAESTRO_API_URL === 'string' && MAESTRO_API_URL
    ? MAESTRO_API_URL
    : 'http://localhost:8080';
function checked(response, operation) {
  if (!response.ok) {
    throw new Error(operation + ' failed: HTTP ' + response.status);
  }
  return json(response.body);
}
function clerk(method, route, body) {
  return checked(
    http.request('https://api.clerk.com/v1' + route, {
      method: method,
      headers: {
        Authorization: 'Bearer ' + MAESTRO_CLERK_SECRET_KEY,
        'Content-Type': 'application/json',
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    }),
    'Clerk ' + method,
  );
}
var users = clerk(
  'GET',
  '/users?email_address=' + encodeURIComponent(output.email),
);
if (users.length !== 1)
  throw new Error('Expected exactly one flow-owned Clerk user');
var session = clerk('POST', '/sessions', { user_id: users[0].id });
var token = clerk('POST', '/sessions/' + session.id + '/tokens', {
  expires_in_seconds: 3600,
}).jwt;
var headers = {
  Authorization: 'Bearer ' + token,
  'Content-Type': 'application/json',
};
function api(method, route, body) {
  return checked(
    http.request(base + route, {
      method: method,
      headers: headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    }),
    'Barcode setup ' + method + ' ' + route,
  );
}
try {
  var me = api('GET', '/v1/me');
  if (me.memberships.length !== 1)
    throw new Error('Expected one flow-owned store');
  headers['X-Store-Id'] = me.memberships[0].store.id;
  var image = checked(
    http.post(base + '/v1/images', {
      headers: {
        Authorization: headers.Authorization,
        'X-Store-Id': headers['X-Store-Id'],
      },
      multipartForm: {
        purpose: 'enrollment',
        image: {
          filePath:
            '../../../backend/crates/recognition/tests/fixtures/receipts/receipt-1.jpg',
          mediaType: 'image/jpeg',
        },
      },
    }),
    'Barcode image upload',
  );
  var hex = Date.now().toString(16).padStart(12, '0');
  var id =
    hex.slice(0, 8) +
    '-' +
    hex.slice(8) +
    '-7000-8000-' +
    Math.floor(Math.random() * 0xffffffffffff)
      .toString(16)
      .padStart(12, '0');
  api('POST', '/v1/products', {
    id: id,
    name:
      typeof PRODUCT_NAME !== 'undefined' && PRODUCT_NAME
        ? PRODUCT_NAME
        : 'Hang ma vach',
    price: 15000,
    barcode:
      typeof BARCODE !== 'undefined' && BARCODE ? BARCODE : '4006381333931',
    image_ids: [image.id],
    force_new: true,
  });
} finally {
  clerk('POST', '/sessions/' + session.id + '/revoke', {});
}
