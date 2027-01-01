// Exercise the real routers, session store and MSAL client; replace only the network (token endpoint and Graph).
const assert = require('assert').strict;
const http = require('http');
const { once } = require('events');

async function listen(server) {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    return `http://127.0.0.1:${server.address().port}`;
}

const TENANT = '11111111-1111-1111-1111-111111111111';
const USER = '22222222-2222-2222-2222-222222222222';
const encode = value => Buffer.from(JSON.stringify(value)).toString('base64url');

function tokenResponse({ grant_type, client_id }, authority, nonce) {
    const now = Math.floor(Date.now() / 1000);
    const claims = { aud: client_id, iss: `${authority}/v2.0`, iat: now, nbf: now, exp: now + 3600,
        oid: USER, sub: 'mock-sub', tid: TENANT, preferred_username: 'mock-user', name: 'Mock User', ver: '2.0' };
    // Like Entra, return the nonce only if the authorization request sent one.
    if (nonce && grant_type === 'authorization_code') claims.nonce = nonce;
    return {
        token_type: 'Bearer', scope: 'openid profile offline_access' + (grant_type === 'refresh_token' ? ' User.Read' : ''), expires_in: 3600, ext_expires_in: 3600,
        access_token: `offline-${grant_type}`, refresh_token: 'offline-refresh',
        id_token: `${encode({ alg: 'none', typ: 'JWT' })}.${encode(claims)}.offline`,
        client_info: encode({ uid: USER, utid: TENANT })
    };
}

async function run() {
    let graphRequest;
    const graph = http.createServer((req, res) => {
        graphRequest = [req.method, req.url, req.headers.authorization];
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ displayName: 'Mock Graph profile' }));
    });
    let app;
    try {
        Object.assign(process.env, {
            GRAPH_API_ENDPOINT: await listen(graph) + '/',
            CLOUD_INSTANCE: 'https://login.microsoftonline.com/', TENANT_ID: TENANT,
            CLIENT_ID: '33333333-3333-3333-3333-333333333333', CLIENT_SECRET: 'not-a-credential',
            EXPRESS_SESSION_SECRET: 'offline-only', REDIRECT_URI: 'http://localhost:3000/auth/redirect',
            POST_LOGOUT_REDIRECT_URI: 'http://localhost:3000'
        });
        const provider = require('../auth/AuthProvider');
        const { authority } = provider.msalConfig.auth;
        provider.msalConfig.auth.cloudDiscoveryMetadata = JSON.stringify({
            tenant_discovery_endpoint: `${authority}/v2.0/.well-known/openid-configuration`, 'api-version': '1.1',
            metadata: [{ preferred_network: 'login.microsoftonline.com', preferred_cache: 'login.windows.net',
                aliases: ['login.microsoftonline.com', 'login.windows.net'] }]
        });
        provider.msalConfig.auth.authorityMetadata = JSON.stringify({
            issuer: `${authority}/v2.0`, authorization_endpoint: `${authority}/oauth2/v2.0/authorize`,
            token_endpoint: `${authority}/oauth2/v2.0/token`, end_session_endpoint: `${authority}/oauth2/v2.0/logout`,
            jwks_uri: `${authority}/discovery/v2.0/keys`
        });
        const tokenRequests = [];
        let interactionRequired = false;
        let nonce;
        provider.msalConfig.system.networkClient = {
            sendGetRequestAsync: async url => { throw new Error(`Unexpected GET ${url}`); },
            sendPostRequestAsync: async (url, { body }) => {
                assert.equal(new URL(url).origin + new URL(url).pathname, `${authority}/oauth2/v2.0/token`);
                const form = Object.fromEntries(new URLSearchParams(body));
                tokenRequests.push(form);
                if (interactionRequired) return { status: 400, headers: {}, body: {
                    error: 'invalid_grant', suberror: 'consent_required', error_description: 'offline consent required' } };
                return { status: 200, headers: {}, body: tokenResponse(form, authority, nonce) };
            }
        };
        app = http.createServer(require('../app'));
        const base = await listen(app);
        const axios = require('axios').create({ baseURL: base, proxy: false, maxRedirects: 0, validateStatus: () => true });
        const redirect = (response, target) => {
            assert.equal(response.status, 302);
            assert.equal(response.headers.location, target);
        };
        const authorizeRequest = response => {
            assert.equal(response.status, 302);
            const url = new URL(response.headers.location);
            assert.equal(url.origin + url.pathname, `${authority}/oauth2/v2.0/authorize`);
            nonce = url.searchParams.get('nonce');
            return Object.fromEntries(url.searchParams);
        };
        redirect(await axios.get('/users/profile'), '/auth/signin');
        const login = await axios.get('/auth/signin');
        const authorize = authorizeRequest(login);
        assert.equal(authorize.response_mode, 'form_post');
        assert.equal(authorize.redirect_uri, process.env.REDIRECT_URI);
        assert.equal(authorize.client_id, process.env.CLIENT_ID);
        assert.equal(authorize.code_challenge_method, 'S256');
        console.log('PASS sign-in redirect');

        const headers = { Cookie: login.headers['set-cookie'][0].split(';')[0] };
        const callback = state => axios.post('/auth/redirect', new URLSearchParams({ state, code: 'offline-code' }), { headers });
        assert.equal((await callback('forged-state')).status, 500);
        assert.equal(tokenRequests.length, 0);
        redirect(await callback(authorize.state), '/');
        const redeem = tokenRequests.pop();
        assert.equal(redeem.grant_type, 'authorization_code');
        assert.equal(redeem.code, 'offline-code');
        assert.equal(require('crypto').createHash('sha256').update(redeem.code_verifier).digest('base64url'), authorize.code_challenge);
        assert.match((await axios.get('/', { headers })).data, /Hi mock-user!/);
        console.log('PASS callback and authenticated session');

        interactionRequired = true;
        const consent = authorizeRequest(await axios.get('/auth/acquireToken', { headers }));
        assert.ok(consent.scope.split(' ').includes('User.Read'));
        assert.equal(tokenRequests.pop().grant_type, 'refresh_token');
        interactionRequired = false;
        console.log('PASS interaction required redirects to sign-in');

        redirect(await axios.get('/auth/acquireToken', { headers }), '/users/profile');
        const silent = tokenRequests.pop();
        assert.equal(silent.refresh_token, 'offline-refresh');
        assert.ok(silent.scope.split(' ').includes('User.Read'));
        const profile = await axios.get('/users/profile', { headers });
        assert.equal(profile.status, 200);
        assert.match(profile.data, /Mock Graph profile/);
        assert.deepEqual(graphRequest, ['GET', '/v1.0/me', 'Bearer offline-refresh_token']);
        console.log('PASS delegated Graph profile (HTTP mock)');
        redirect(await axios.get('/auth/signout', { headers }), provider.msalConfig.auth.authority +
            '/oauth2/v2.0/logout?post_logout_redirect_uri=' + process.env.POST_LOGOUT_REDIRECT_URI);
        redirect(await axios.get('/users/profile', { headers }), '/auth/signin');
        console.log('PASS logout invalidates session');
    } finally {
        if (app) app.close();
        graph.close();
    }
}

run().catch(error => { console.error(error.stack); process.exitCode = 1; });
