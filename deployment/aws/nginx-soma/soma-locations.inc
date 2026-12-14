# Soma on GEPER's own host name (soma-chatbot/README.md, "Staff sign-in"): Soma reads the staff session cookie, which the browser sends
# only to GEPER's host, so the one-site proxy serves Soma's four path families beside the staff portal and the API. The clinical API uses
# none of these paths (docs/api/clinical-openapi.json). Mounted (this whole folder) at /etc/nginx/extra by docker-compose.aws.soma.yml and included
# inside the https server block of deployment/staff-portal/templates/staff-portal.conf.template. Plain nginx: no template variables.
#
# The upstream is a VARIABLE resolved through Docker's own DNS at request time, so the proxy still starts while Soma is down or not yet
# deployed (those paths then answer 502) and picks Soma up again after it is recreated with a new address.
resolver 127.0.0.11 valid=30s ipv6=off;

location = /soma {
    include /etc/nginx/conf.d/security-headers.inc;
    set $soma_upstream http://soma-web:8765;
    proxy_pass $soma_upstream;
    include /etc/nginx/extra/soma-proxy.inc.part;
}

location ~ ^/(api|static|ext)/ {
    include /etc/nginx/conf.d/security-headers.inc;
    set $soma_upstream http://soma-web:8765;
    proxy_pass $soma_upstream;
    include /etc/nginx/extra/soma-proxy.inc.part;
}
