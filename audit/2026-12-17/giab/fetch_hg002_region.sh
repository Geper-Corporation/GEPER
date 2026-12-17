#!/usr/bin/env bash
# Fetches a SMALL public GIAB HG002 region (no patient data): reads from the NHGRI 60x novoalign GRCh38 BAM, the NIST v4.2.1
# benchmark VCF + BED for the same region, and UCSC hg38 chr20. Remote region reads use htslib's HTTP range requests.
# Usage: fetch_hg002_region.sh <out_dir> [region]     (default chr20:10000000-10500000)
set -euo pipefail
out=$1; region=${2:-chr20:10000000-10500000}
mkdir -p "$out"; cd "$out"
G=https://ftp-trace.ncbi.nlm.nih.gov/ReferenceSamples/giab
BAM=$G/data/AshkenazimTrio/HG002_NA24385_son/NIST_HiSeq_HG002_Homogeneity-10953946/NHGRI_Illumina300X_AJtrio_novoalign_bams/HG002.GRCh38.60x.1.bam
TRUTH=$G/release/AshkenazimTrio/HG002_NA24385_son/NISTv4.2.1/GRCh38/HG002_GRCh38_1_22_v4.2.1_benchmark.vcf.gz
BED=$G/release/AshkenazimTrio/HG002_NA24385_son/NISTv4.2.1/GRCh38/HG002_GRCh38_1_22_v4.2.1_benchmark_noinconsistent.bed
chrom=${region%%:*}; span=${region#*:}; start=${span%-*}; end=${span#*-}
[ -s chr20.fa ] || { curl -fsSL https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chr20.fa.gz | gunzip > chr20.fa; samtools faidx chr20.fa; }
[ -s truth.vcf.gz ] || { tabix -h "$TRUTH" "$region" | bgzip > truth.vcf.gz; tabix -p vcf truth.vcf.gz; }
[ -s truth.bed ] || curl -fsSL "$BED" | awk -v c="$chrom" -v s="$start" -v e="$end" 'BEGIN{OFS="\t"} $1==c && $3>s && $2<e {if($2<s)$2=s; if($3>e)$3=e; print}' > truth.bed
if [ ! -s reads_R1.fastq.gz ]; then
  samtools view -b -o region.bam "$BAM" "$region"
  samtools collate -u -O region.bam | samtools fastq -1 reads_R1.fastq.gz -2 reads_R2.fastq.gz -0 /dev/null -s /dev/null -n -
  rm -f region.bam ./*.bai
fi
ls -la
