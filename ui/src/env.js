// Where the page is running: ?theme / ?mobile are added by the DWC plugin page, which shows this page in an iframe.
export const query = new URLSearchParams(window.location.search);
export const embedded = window.parent !== window;
export const PLUGIN = "duetLapse3"; // The source name in messages to and from the DWC plugin page

// The origin of the page this one is shown in (DWC) - "" if it can't be told (e.g. no referrer), then any parent is accepted
function originOf(url) {
	try {
		return url ? new URL(url).origin : "";
	} catch {
		return "";
	}
}
const parentOrigin = embedded ? (window.location.ancestorOrigins?.[0] || originOf(document.referrer)) : "";

// True for a message from the DWC plugin page this page is shown in
export function fromParent(event) {
	return event.source === window.parent && (!parentOrigin || event.origin === parentOrigin) && event.data?.source === PLUGIN;
}
