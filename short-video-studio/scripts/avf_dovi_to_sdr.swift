import Foundation
import AVFoundation
import CoreMedia
import VideoToolbox

// Apple AVFoundation native Dolby Vision (Profile 8.4) / BT.2100 HLG -> 10-bit ProRes 422 LT SDR BT.709
// Includes a 5-frame Dolby Vision RPU decoder warmup pre-roll so frame 0 NEVER flashes un-tonemapped HLG.
// Usage:
//   avf_dovi_to_sdr <src_video> <dst_mov>
//   avf_dovi_to_sdr <src_video> <start_sec> <dur_sec> <dst_mov>

let args = CommandLine.arguments
let srcPath: String
let dstPath: String
let reqStartSec: Double
let reqDurSec: Double?

if args.count == 3 {
    srcPath = args[1]
    dstPath = args[2]
    reqStartSec = 0.0
    reqDurSec = nil
} else if args.count >= 5,
          let s = Double(args[2]),
          let d = Double(args[3]),
          d > 0 {
    srcPath = args[1]
    reqStartSec = s
    reqDurSec = d
    dstPath = args[4]
} else {
    fputs("Usage: avf_dovi_to_sdr <src_video> [<start_sec> <dur_sec>] <dst_mov>\n", stderr)
    exit(2)
}

let srcURL = URL(fileURLWithPath: srcPath)
let dstURL = URL(fileURLWithPath: dstPath)
try? FileManager.default.removeItem(at: dstURL)

let asset = AVURLAsset(url: srcURL)
let sem = DispatchSemaphore(value: 0)
var exitCode: Int32 = 0

Task {
    do {
        let vTracks = try await asset.loadTracks(withMediaType: .video)
        guard let srcV = vTracks.first else {
            throw NSError(domain: "avf_dovi_to_sdr", code: 1, userInfo: [NSLocalizedDescriptionKey: "No video track found"])
        }
        let natSize = try await srcV.load(.naturalSize)
        let prefTx = try await srcV.load(.preferredTransform)
        let assetDur = try await asset.load(.duration)

        // Compute rotated display bounds and shift origin to (0, 0)
        let rawRect = CGRect(origin: .zero, size: natSize).applying(prefTx)
        let outW = max(2, Int(round(abs(rawRect.width))) & ~1)
        let outH = max(2, Int(round(abs(rawRect.height))) & ~1)
        let normTx = prefTx.concatenating(CGAffineTransform(translationX: -rawRect.origin.x, y: -rawRect.origin.y))

        let fps: Int32 = 30
        let frameDur = CMTime(value: 1, timescale: fps)
        let warmupFrames = 5
        let warmupDur = CMTime(value: Int64(warmupFrames), timescale: fps) // exact 5/30s

        let clampedStart = max(0.0, reqStartSec)
        let startT = CMTime(seconds: clampedStart, preferredTimescale: 600)
        let remainDur = CMTimeSubtract(assetDur, startT)
        if CMTimeGetSeconds(remainDur) <= 0.02 {
            throw NSError(domain: "avf_dovi_to_sdr", code: 2, userInfo: [NSLocalizedDescriptionKey: "start_sec exceeds asset duration"])
        }
        let actualDur: CMTime
        if let d = reqDurSec {
            actualDur = CMTimeMinimum(CMTime(seconds: d, preferredTimescale: 600), remainDur)
        } else {
            actualDur = remainDur
        }

        let comp = AVMutableComposition()
        guard let dstV = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid) else {
            throw NSError(domain: "avf_dovi_to_sdr", code: 3, userInfo: [NSLocalizedDescriptionKey: "Failed to add mutable track"])
        }

        // Insert exact 5-frame RPU warmup prefix BEFORE the requested range so frame 0 never flashes
        let totalCompDur: CMTime
        if CMTimeCompare(startT, warmupDur) >= 0 {
            let preStart = CMTimeSubtract(startT, warmupDur)
            let combinedDur = CMTimeAdd(warmupDur, actualDur)
            try dstV.insertTimeRange(CMTimeRange(start: preStart, duration: combinedDur), of: srcV, at: .zero)
            totalCompDur = combinedDur
        } else {
            let safeWarmDur = CMTimeMinimum(warmupDur, remainDur)
            try dstV.insertTimeRange(CMTimeRange(start: startT, duration: safeWarmDur), of: srcV, at: .zero)
            try dstV.insertTimeRange(CMTimeRange(start: startT, duration: actualDur), of: srcV, at: safeWarmDur)
            totalCompDur = CMTimeAdd(safeWarmDur, actualDur)
        }

        let vComp = AVMutableVideoComposition()
        vComp.renderSize = CGSize(width: outW, height: outH)
        vComp.frameDuration = frameDur
        // Force Apple ColorSync / Dolby Vision 8.4 RPU -> SDR BT.709 tone mapping
        vComp.colorPrimaries = AVVideoColorPrimaries_ITU_R_709_2
        vComp.colorTransferFunction = AVVideoTransferFunction_ITU_R_709_2
        vComp.colorYCbCrMatrix = AVVideoYCbCrMatrix_ITU_R_709_2

        let inst = AVMutableVideoCompositionInstruction()
        inst.timeRange = CMTimeRange(start: .zero, duration: totalCompDur)
        let layerInst = AVMutableVideoCompositionLayerInstruction(assetTrack: dstV)
        layerInst.setTransform(normTx, at: .zero)
        inst.layerInstructions = [layerInst]
        vComp.instructions = [inst]

        let reader = try AVAssetReader(asset: comp)
        let readerOut = AVAssetReaderVideoCompositionOutput(
            videoTracks: [dstV],
            videoSettings: [
                kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_422YpCbCr10
            ]
        )
        readerOut.videoComposition = vComp
        reader.add(readerOut)

        let writer = try AVAssetWriter(outputURL: dstURL, fileType: .mov)
        let writerIn = AVAssetWriterInput(mediaType: .video, outputSettings: [
            AVVideoCodecKey: AVVideoCodecType.proRes422LT,
            AVVideoWidthKey: outW,
            AVVideoHeightKey: outH,
            AVVideoColorPropertiesKey: [
                AVVideoColorPrimariesKey: AVVideoColorPrimaries_ITU_R_709_2,
                AVVideoTransferFunctionKey: AVVideoTransferFunction_ITU_R_709_2,
                AVVideoYCbCrMatrixKey: AVVideoYCbCrMatrix_ITU_R_709_2,
            ],
        ])
        writerIn.expectsMediaDataInRealTime = false
        let adaptor = AVAssetWriterInputPixelBufferAdaptor(
            assetWriterInput: writerIn,
            sourcePixelBufferAttributes: [
                kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_422YpCbCr10,
                kCVPixelBufferWidthKey as String: outW,
                kCVPixelBufferHeightKey as String: outH,
            ]
        )
        writer.add(writerIn)

        guard reader.startReading() else {
            throw reader.error ?? NSError(domain: "avf_dovi_to_sdr", code: 4, userInfo: [NSLocalizedDescriptionKey: "AVAssetReader failed to start"])
        }
        guard writer.startWriting() else {
            throw writer.error ?? NSError(domain: "avf_dovi_to_sdr", code: 5, userInfo: [NSLocalizedDescriptionKey: "AVAssetWriter failed to start"])
        }
        writer.startSession(atSourceTime: .zero)

        let skipCount = Int(round(CMTimeGetSeconds(CMTimeSubtract(totalCompDur, actualDur)) * Double(fps)))
        var framesSeen = 0
        var framesWritten = 0
        let queue = DispatchQueue(label: "svs.avf.dovi.sdr")
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            writerIn.requestMediaDataWhenReady(on: queue) {
                while writerIn.isReadyForMoreMediaData {
                    if let sbuf = readerOut.copyNextSampleBuffer() {
                        defer { framesSeen += 1 }
                        if framesSeen < skipCount {
                            continue
                        }
                        guard let pixBuf = CMSampleBufferGetImageBuffer(sbuf) else {
                            continue
                        }
                        let outPts = CMTime(value: Int64(framesWritten), timescale: fps)
                        if adaptor.append(pixBuf, withPresentationTime: outPts) {
                            framesWritten += 1
                        } else {
                            writerIn.markAsFinished()
                            cont.resume()
                            return
                        }
                    } else {
                        writerIn.markAsFinished()
                        cont.resume()
                        return
                    }
                }
            }
        }

        if reader.status == .failed {
            throw reader.error ?? NSError(domain: "avf_dovi_to_sdr", code: 6, userInfo: [NSLocalizedDescriptionKey: "AVAssetReader failed mid-stream"])
        }
        await writer.finishWriting()
        if writer.status != .completed || framesWritten == 0 {
            throw writer.error ?? NSError(domain: "avf_dovi_to_sdr", code: 7, userInfo: [NSLocalizedDescriptionKey: "AVAssetWriter did not complete (status=\(writer.status.rawValue), frames=\(framesWritten))"])
        }
    } catch {
        fputs("avf_dovi_to_sdr ERROR: \(error)\n", stderr)
        exitCode = 1
    }
    sem.signal()
}

sem.wait()
exit(exitCode)
