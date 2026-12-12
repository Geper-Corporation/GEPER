"""
QA-OBS-007, part 2: the orchestrator STREAMS the input VCF in bounded chunks instead of holding every record.

Part 1 (`test_qa_obs_007_vcf_parser_memory.py`) made each record smaller; that alone did not close the finding, because `GeperPipeline.run()` still did
`variants = list(parser.iter_variants())`. Now `run()` makes one cheap scan (record count + set of chromosome names), then re-reads the file in chunks of at
most `CONFIG.VCF_CHUNK_SIZE` for the batch prefetches and again for the per-variant work, so the number of live Variant records is bounded by the chunk size.

Pinned here, through the REAL `GeperPipeline.run()` (only the per-variant work and the network prefetches are replaced):
* the live Variant count never exceeds the chunk size while variants are processed;
* chunk sizes, file order and `--max-variants` are honoured, and the results equal the previous (list) behaviour;
* the assembly preflight still sees the chromosomes of ALL records, not just the first chunk;
* an empty VCF, a malformed VCF and a checkpoint resume behave as before;
* the memory used to walk a large VCF in chunks is a small fraction of holding it.
"""

import gc
import os
import sys
import tracemalloc
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pipeline.orchestrator as orchestrator  # noqa: E402
from pipeline.sequence_context import SequenceContextGenerator  # noqa: E402
from pipeline.vcf_parser import Variant, VCFParser  # noqa: E402
from tests.test_pipe01_03_resume_guard import _RunHarness, _result  # noqa: E402
from utils.exceptions import PipelineError  # noqa: E402

HEADER = "##fileformat=VCFv4.2\n##reference=GRCh38\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"


def _vcf(n, chrom="17", start=1000):
    return HEADER + "".join(f"{chrom}\t{start + i}\t.\tC\tT\t100\tPASS\t.\tGT\t0/1\n" for i in range(n))


def _live_variants():
    gc.collect()
    return sum(1 for o in gc.get_objects() if type(o) is Variant)


class _Streaming(_RunHarness):
    def _run_streaming(self, vcf_path, chunk_size, max_variants=None, resume=True, observe=None):
        pipeline = self._pipeline()
        self.chunks = []
        self.live = []

        def fake_process(variant):
            self.processed.append((variant.chrom, variant.pos, variant.ref, variant.alt))
            if observe:
                self.live.append(_live_variants())
            return _result(variant.chrom, variant.pos, variant.ref, variant.alt)

        def record_chunk(variants):
            self.chunks.append(len(variants))

        with (
            mock.patch.object(orchestrator, "_vcf_chunk_size", lambda: max(1, chunk_size)),
            # `new=` (not `side_effect=`): a MagicMock would record every call argument, i.e. keep every Variant alive
            mock.patch.object(pipeline, "_process_variant", new=fake_process),
            mock.patch.object(SequenceContextGenerator, "prefetch_regions", lambda *a, **k: None),
            mock.patch.object(pipeline, "_prefetch_mmsplice_results", record_chunk),
            mock.patch.object(pipeline, "_run_startup_validation", lambda: None),
            mock.patch.object(pipeline.report_generator, "write", lambda *a, **k: None),
            mock.patch.object(orchestrator, "generate_pdf", lambda *a, **k: None),
            mock.patch.object(orchestrator, "generate_short_pdf", lambda *a, **k: None, create=True),
        ):
            return pipeline.run(vcf_path, max_variants=max_variants, resume=resume)


class TestTheInputIsStreamedInBoundedChunks(_Streaming):
    def test_the_live_variant_count_never_exceeds_the_chunk_size(self):
        vcf = self._write("big.vcf", _vcf(60))
        base = _live_variants()
        self._run_streaming(vcf, chunk_size=7, observe=True)
        self.assertEqual(len(self.processed), 60)
        self.assertLessEqual(max(self.live) - base, 7, self.live)
        # the control: the old behaviour would have held all 60 at the first call
        self.assertGreater(60, 7)

    def test_the_prefetch_sees_chunks_of_exactly_the_configured_size_and_a_short_last_one(self):
        self._run_streaming(self._write("a.vcf", _vcf(25)), chunk_size=10)
        self.assertEqual(self.chunks, [10, 10, 5])

    def test_the_variants_are_processed_in_file_order_and_the_document_holds_them_all(self):
        doc = self._run_streaming(self._write("a.vcf", _vcf(23)), chunk_size=4)
        self.assertEqual([p[1] for p in self.processed], list(range(1000, 1023)))
        self.assertEqual([v["variant"]["pos"] for v in doc["variants"]], list(range(1000, 1023)))

    def test_the_result_is_the_same_whatever_the_chunk_size(self):
        vcf = self._write("a.vcf", _vcf(31))
        small = self._run_streaming(vcf, chunk_size=3)
        small_positions = [v["variant"]["pos"] for v in small["variants"]]
        self.processed.clear()
        os_out = self.out
        self.out = os.path.join(self._tmp.name, "out2")
        large = self._run_streaming(vcf, chunk_size=1000)
        self.assertEqual(small_positions, [v["variant"]["pos"] for v in large["variants"]])
        self.assertEqual(small["run_fingerprint"], large["run_fingerprint"])
        self.out = os_out

    def test_max_variants_stops_the_stream_early(self):
        self._run_streaming(self._write("a.vcf", _vcf(50)), chunk_size=5, max_variants=12)
        self.assertEqual(len(self.processed), 12)
        self.assertEqual(self.chunks, [5, 5, 2])

    def test_a_non_positive_chunk_size_is_treated_as_one(self):
        self._run_streaming(self._write("a.vcf", _vcf(3)), chunk_size=0)
        self.assertEqual(self.chunks, [1, 1, 1])


class TestRunLevelDecisionsStillSeeEveryRecord(_Streaming):
    def test_the_assembly_preflight_receives_the_chromosomes_of_all_records_not_only_the_first_chunk(self):
        text = HEADER + "".join(f"M\t{100 + i}\t.\tA\tG\t100\tPASS\t.\tGT\t0/1\n" for i in range(6)) + "17\t500\t.\tC\tT\t100\tPASS\t.\tGT\t0/1\n"
        seen = {}
        real = orchestrator.validate_assembly

        def spy(header_lines, cli_assembly, record_chroms=None):
            seen["chroms"] = list(record_chroms or [])
            return real(header_lines, cli_assembly, record_chroms=record_chroms)

        with mock.patch.object(orchestrator, "validate_assembly", spy):
            self._run_streaming(self._write("m.vcf", text), chunk_size=3)
        self.assertEqual(sorted(seen["chroms"]), ["17", "M"])

    def test_an_empty_vcf_is_still_refused(self):
        with self.assertRaises(PipelineError) as ctx:
            self._run_streaming(self._write("e.vcf", HEADER), chunk_size=5)
        self.assertIn("no usable variant records", str(ctx.exception))

    def test_a_malformed_vcf_is_still_a_fatal_parse_error(self):
        with self.assertRaises(PipelineError) as ctx:
            self._run_streaming(self._write("bad.vcf", "17\t100\t.\tC\tT\n"), chunk_size=5)
        self.assertIn("Fatal error parsing input VCF", str(ctx.exception))

    def test_a_resume_of_the_same_input_reprocesses_nothing_under_chunking(self):
        vcf = self._write("a.vcf", _vcf(14))
        self._run_streaming(vcf, chunk_size=4)
        self.assertEqual(len(self.processed), 14)
        self.processed.clear()
        doc = self._run_streaming(vcf, chunk_size=4)
        self.assertEqual(self.processed, [])
        self.assertEqual(len(doc["variants"]), 14)


class TestTheMemoryOfAWalkOverALargeVcf(unittest.TestCase):
    def test_walking_in_chunks_peaks_far_below_holding_the_list(self):
        import tempfile

        n = 20000
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "big.vcf")
            with open(path, "w") as fh:
                fh.write(_vcf(n))

            def peak(fn):
                gc.collect()
                tracemalloc.start()
                try:
                    fn()
                    return tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()

            def hold_all():
                VCFParser(path).parse()

            def stream():
                with mock.patch.object(orchestrator, "_vcf_chunk_size", lambda: 250):
                    total = 0
                    for chunk in orchestrator.GeperPipeline._iter_variant_chunks(path, None):
                        total += len(chunk)
                    assert total == n

            held, streamed = peak(hold_all), peak(stream)
        self.assertLess(streamed, held * 0.15, f"chunked peak {streamed} B vs whole-list peak {held} B")


if __name__ == "__main__":
    unittest.main()
