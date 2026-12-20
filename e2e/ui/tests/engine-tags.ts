/**
 * Tags naming what a test needs of the browser engine. A project whose engine lacks it
 * leaves the tagged tests out of its run (`grepInvert` in the config).
 */

/** The test renders a server stream read through `fetch`, which Linux WebKit delivers unreliably. */
export const FETCH_STREAMS_TAG = '@fetch-streams';

/** The details of a test that renders such a stream. */
export const usesFetchStreams = { tag: FETCH_STREAMS_TAG };
