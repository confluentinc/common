/*
 * Copyright 2026 Confluent Inc.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

package io.confluent.tools.sbom;

import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.TreeSet;
import java.util.UUID;

/**
 * Writes a CycloneDX 1.5 JSON SBOM from a manifest written by sbom.bzl.
 *
 * <p>Manifest lines (tab-separated): {@code M coord}, the published artifact;
 * {@code C coord jar}, a component; {@code D from to}, a dependency edge.
 * Coordinates are {@code group:artifact[:type[:classifier]]:version}.
 */
public final class CycloneDxSbom {

  // The algorithms and order cyclonedx-maven-plugin writes.
  private static final String[][] HASHES = {
      {"MD5", "MD5"},
      {"SHA-1", "SHA-1"},
      {"SHA-256", "SHA-256"},
      {"SHA-512", "SHA-512"},
      {"SHA-384", "SHA-384"},
      {"SHA3-384", "SHA3-384"},
      {"SHA3-256", "SHA3-256"},
      {"SHA3-512", "SHA3-512"},
  };

  private CycloneDxSbom() {}

  public static void main(String[] args) throws Exception {
    if (args.length != 2) {
      throw new IllegalArgumentException("usage: CycloneDxSbom <manifest> <output.json>");
    }
    String root = null;
    Map<String, Path> jars = new TreeMap<>();
    Map<String, TreeSet<String>> edges = new TreeMap<>();
    for (String line : Files.readAllLines(Paths.get(args[0]), StandardCharsets.UTF_8)) {
      if (line.isEmpty()) {
        continue;
      }
      String[] f = line.split("\t", -1);
      switch (f[0]) {
        case "M":
          root = f[1];
          break;
        case "C":
          jars.putIfAbsent(f[1], Paths.get(f[2]));
          break;
        case "D":
          edges.computeIfAbsent(f[1], k -> new TreeSet<>()).add(f[2]);
          break;
        default:
          throw new IllegalArgumentException("bad manifest line: " + line);
      }
    }
    if (root == null) {
      throw new IllegalArgumentException("manifest has no M line");
    }
    jars.remove(root);

    TreeSet<String> refs = new TreeSet<>(jars.keySet());
    refs.add(root);
    StringBuilder json = new StringBuilder();
    json.append("{\n");
    json.append("  \"bomFormat\" : \"CycloneDX\",\n");
    json.append("  \"specVersion\" : \"1.5\",\n");
    String seed = purl(root) + "|" + String.join("|", jars.keySet());
    json.append("  \"serialNumber\" : \"urn:uuid:")
        .append(UUID.nameUUIDFromBytes(seed.getBytes(StandardCharsets.UTF_8)))
        .append("\",\n");
    json.append("  \"version\" : 1,\n");
    json.append("  \"metadata\" : {\n");
    json.append("    \"lifecycles\" : [ { \"phase\" : \"build\" } ],\n");
    json.append("    \"tools\" : { \"components\" : [ { \"type\" : \"application\", ")
        .append("\"name\" : \"common-bazel-sbom\" } ] },\n");
    json.append("    \"component\" : ");
    component(json, root, null, "    ");
    json.append(",\n");
    json.append("    \"properties\" : [ { \"name\" : \"bazel.scopes\", ")
        .append("\"value\" : \"deps,runtime_deps,exports,test deps\" } ]\n");
    json.append("  },\n");
    json.append("  \"components\" : [");
    String sep = "\n    ";
    for (Map.Entry<String, Path> e : jars.entrySet()) {
      json.append(sep);
      component(json, e.getKey(), e.getValue(), "    ");
      sep = ",\n    ";
    }
    json.append("\n  ],\n");
    json.append("  \"dependencies\" : [");
    sep = "\n    ";
    for (String ref : refs) {
      json.append(sep).append("{ \"ref\" : ").append(str(purl(ref))).append(", \"dependsOn\" : [");
      String dsep = " ";
      for (String to : edges.getOrDefault(ref, new TreeSet<>())) {
        if (refs.contains(to)) {
          json.append(dsep).append(str(purl(to)));
          dsep = ", ";
        }
      }
      json.append(dsep.equals(" ") ? "] }" : " ] }");
      sep = ",\n    ";
    }
    json.append("\n  ]\n}\n");
    Files.write(Paths.get(args[1]), json.toString().getBytes(StandardCharsets.UTF_8));
  }

  private static void component(StringBuilder json, String coord, Path jar, String indent)
      throws IOException, NoSuchAlgorithmException {
    String[] c = parse(coord);
    String purl = purl(coord);
    json.append("{\n");
    json.append(indent).append("  \"type\" : \"library\",\n");
    json.append(indent).append("  \"bom-ref\" : ").append(str(purl)).append(",\n");
    json.append(indent).append("  \"group\" : ").append(str(c[0])).append(",\n");
    json.append(indent).append("  \"name\" : ").append(str(c[1])).append(",\n");
    json.append(indent).append("  \"version\" : ").append(str(c[4])).append(",\n");
    if (jar != null) {
      json.append(indent).append("  \"scope\" : \"required\",\n");
      json.append(indent).append("  \"hashes\" : [");
      List<String> digests = digests(jar);
      for (int i = 0; i < HASHES.length; i++) {
        json.append(i == 0 ? " " : ", ")
            .append("{ \"alg\" : ").append(str(HASHES[i][0]))
            .append(", \"content\" : ").append(str(digests.get(i))).append(" }");
      }
      json.append(" ],\n");
    }
    json.append(indent).append("  \"purl\" : ").append(str(purl)).append("\n");
    json.append(indent).append("}");
  }

  /** Returns {group, artifact, type, classifier, version}. */
  private static String[] parse(String coord) {
    String[] p = coord.split(":");
    switch (p.length) {
      case 3:
        return new String[] {p[0], p[1], "jar", "", p[2]};
      case 4:
        return new String[] {p[0], p[1], p[2], "", p[3]};
      case 5:
        return new String[] {p[0], p[1], p[2], p[3], p[4]};
      default:
        throw new IllegalArgumentException("bad coordinate: " + coord);
    }
  }

  private static String purl(String coord) {
    String[] c = parse(coord);
    String qualifiers = (c[3].isEmpty() ? "" : "classifier=" + c[3] + "&") + "type=" + c[2];
    return "pkg:maven/" + c[0] + "/" + c[1] + "@" + c[4] + "?" + qualifiers;
  }

  private static List<String> digests(Path jar) throws IOException, NoSuchAlgorithmException {
    MessageDigest[] mds = new MessageDigest[HASHES.length];
    for (int i = 0; i < HASHES.length; i++) {
      mds[i] = MessageDigest.getInstance(HASHES[i][1]);
    }
    byte[] buf = new byte[1 << 16];
    try (InputStream in = Files.newInputStream(jar)) {
      int n;
      while ((n = in.read(buf)) > 0) {
        for (MessageDigest md : mds) {
          md.update(buf, 0, n);
        }
      }
    }
    List<String> out = new ArrayList<>();
    for (MessageDigest md : mds) {
      StringBuilder hex = new StringBuilder();
      for (byte b : md.digest()) {
        hex.append(String.format("%02x", b));
      }
      out.add(hex.toString());
    }
    return out;
  }

  private static String str(String s) {
    StringBuilder out = new StringBuilder("\"");
    for (char ch : s.toCharArray()) {
      if (ch == '"' || ch == '\\') {
        out.append('\\').append(ch);
      } else if (ch < 0x20) {
        out.append(String.format("\\u%04x", (int) ch));
      } else {
        out.append(ch);
      }
    }
    return out.append('"').toString();
  }
}
