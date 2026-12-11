// A file, not inline, so the CSP can forbid inline scripts
window.onload = () => {
  window.ui = SwaggerUIBundle({
    url: "/openapi",
    dom_id: "#swagger-ui",
    validatorUrl: null, // no badge request to validator.swagger.io
  });
};
